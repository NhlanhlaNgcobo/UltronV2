"""Paper simulator: a per-session simulated execution account (WP-S).

Implements :class:`~backend.brokers.base.BrokerAccountSession` so signal,
risk, sizing and accounting code is shared with broker modes (v1.3
section 4). It is **time-driven by incoming quotes** (no wall clock), so the
same code runs live-paper, research simulations and replays.

Realism rules (``backend/brokers/paper/policy.py``):

1. No look-ahead: an order fills on the first quote whose event time is
   ``>= created_at + latency``.
2. Executable sides + adverse modelled slippage; spread never deducted twice.
3. Stops: a long stop triggers when bid <= SL and fills at the bid (beyond the
   stop on a gap); TPs need a trade-through (bid > TP for a long) and fill at
   the TP. When one quote crosses both, the stop is assumed first.
4. Partial fills beyond the modelled top-of-book size (IOC remainder cancelled).
5. Reject probability from the seeded RNG; IOC orders expire if no eligible
   quote arrives within the order's lifetime; no fills while the market is closed.
6. Commissions incl. per-fill minimum; financing at rollover (also while
   EXIT_PENDING) reported cumulatively on the position.
7. One seeded RNG; ids are prefixed with the session id.

Ownership is never asserted by the simulator: records carry the session
label and client order id; the execution layer attributes them.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backend.brokers.base import (
    AccountSnapshot,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerCapabilities,
    BrokerEventHandler,
    DealInfo,
    ExecutionEvent,
    InstrumentSpec,
    OrderHistoryInfo,
    OrderRequest,
    OrderResult,
    PendingOrderInfo,
    PositionInfo,
    ProtectionAmendment,
    ProtectionCapabilities,
    Quote,
    ReconciliationSnapshot,
    REJECT_POSITION_QUANTITY_CHANGED,
)
from backend.brokers.paper.policy import FillPolicy
from backend.calendars.trading_calendar import ScheduleCalendar
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    DealStatus,
    Direction,
    ExecutionEventKind,
    FigureSource,
    FinancingType,
    MarketType,
    OrderHistoryStatus,
    OrderIntent,
    OrderOutcome,
    OrderSide,
    OrderType,
    PnLBasis,
    PositionStatus,
    Provider,
)
from backend.core.errors import CapabilityUnavailableError, ConversionUnavailableError
from backend.core.money import ZERO, Money
from backend.risk.base import ConversionPurpose
from backend.risk.costs import commission_per_fill
from backend.risk.currency_conversion import QuoteCurrencyConverter
from backend.risk.margin import RuleMarginCalculator

__all__ = ["PaperSimulator", "DEFAULT_ORDER_LIFETIME"]

DEFAULT_ORDER_LIFETIME = timedelta(seconds=30)
_ENTRY_SIDE = {Direction.LONG: OrderSide.BUY, Direction.SHORT: OrderSide.SELL}
_EXIT_SIDE = {Direction.LONG: OrderSide.SELL, Direction.SHORT: OrderSide.BUY}


@dataclass
class _Order:
    order_id: str
    kind: OrderIntent
    spec: InstrumentSpec
    direction: Direction
    quantity: Decimal
    created_at: datetime
    expires_at: datetime
    client_order_id: str | None = None
    label: str | None = None
    protection: object | None = None
    position_id: str | None = None
    filled: Decimal = ZERO
    status: OrderHistoryStatus = OrderHistoryStatus.ACCEPTED
    order_type: OrderType = OrderType.MARKET


@dataclass
class _Position:
    position_id: str
    spec: InstrumentSpec
    direction: Direction
    quantity: Decimal
    entry_price: Decimal
    opened_at: datetime
    client_order_id: str | None
    label: str | None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    financing: Money | None = None
    closing: bool = False
    last_rollover: datetime | None = None
    opening_qty: Decimal = ZERO


@dataclass
class _Book:
    deals: list[DealInfo] = field(default_factory=list)
    orders: list[OrderHistoryInfo] = field(default_factory=list)


class PaperSimulator(BrokerAccountSession):
    def __init__(
        self,
        *,
        account_id: str,
        session_id: str,
        account_currency: str,
        initial_balance: Decimal,
        specs: dict[str, InstrumentSpec],  # canonical -> spec (ids re-based to this account)
        fill_policy: FillPolicy,
        seed: int,
        conversion_pairs: dict[str, tuple[str, str]] | None = None,
        display_name: str | None = None,
    ) -> None:
        self._ref = BrokerAccountRef(
            provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED, account_id=account_id,
            display_name=display_name or f"Simulated execution account {account_id}",
            supported_markets=frozenset(s.market_type for s in specs.values()), broker_name="UltronV2 simulator",
            currency=account_currency, can_trade=True, selectable=True,
        )
        self._session_id = session_id
        self._ccy = account_currency
        self._policy = fill_policy
        self._rng = random.Random(seed)
        self.seed = seed
        self._specs_by_symbol = {
            sym: replace(spec, provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED,
                         account_id=account_id, broker_instrument_id=f"{account_id}:{sym}")
            for sym, spec in specs.items()
        }
        self._specs = {s.broker_instrument_id: s for s in self._specs_by_symbol.values()}
        self._symbol_to_id = {s.canonical_symbol: s.broker_instrument_id for s in self._specs.values()}
        self._calendars = {iid: ScheduleCalendar(s.schedule, s.trading_availability) for iid, s in self._specs.items()}
        self._quotes: dict[str, Quote] = {}
        self._now: datetime | None = None
        pairs = {iid: (s.base_currency, s.quote_currency) for iid, s in self._specs.items()}
        pairs.update(conversion_pairs or {})
        self._converter = QuoteCurrencyConverter(pairs=pairs, quote_lookup=self._quotes.get,
                                                 now=lambda: self._now or datetime.now(timezone.utc),
                                                 max_age=timedelta(days=7))
        self._margin = RuleMarginCalculator()
        self._handler: BrokerEventHandler | None = None
        self._orders: dict[str, _Order] = {}
        self._positions: dict[str, _Position] = {}
        self._book = _Book()
        self._seq = 0
        self._balance = Money(initial_balance, account_currency)
        self._spot_quote_cash = Money(initial_balance, account_currency)
        self.created_at: datetime | None = None

    # ------------------------------------------------------------- plumbing
    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self._handler = handler

    @property
    def account(self) -> BrokerAccountRef:
        return self._ref

    @property
    def converter(self) -> QuoteCurrencyConverter:
        return self._converter

    def instrument_id(self, canonical_symbol: str) -> str | None:
        return self._symbol_to_id.get(canonical_symbol)

    def _id(self, kind: str) -> str:
        self._seq += 1
        return f"{self._session_id[:12]}-{kind}{self._seq}"

    async def _emit(self, ev: ExecutionEvent) -> None:
        if self._handler is not None:
            await self._handler(ev)

    # ---------------------------------------------------------- capabilities
    async def capabilities(self) -> BrokerCapabilities:
        markets = self._ref.supported_markets
        spot_only = markets == frozenset({MarketType.CRYPTO_SPOT})
        return BrokerCapabilities(
            provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED, account_id=self._ref.account_id,
            supported_markets=markets, supported_order_types=frozenset({OrderType.MARKET}),
            long_supported=True, short_supported=not spot_only,
            position_mode=AccountPositionMode.SPOT_WALLET if spot_only else AccountPositionMode.HEDGING,
            position_specific_close=True,
            protection=ProtectionCapabilities(attached_stop_loss_on_market=True, attached_take_profit_on_market=True,
                                              relative_protection_only_on_market=False, amend_position_protection=True),
            trading_permitted=True, expected_margin_query=True, broker_pnl_basis=PnLBasis.GROSS,
            account_currency=self._ccy, notes=("simulated execution; not a broker",),
        )

    # ------------------------------------------------------------ market data
    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        return {s: self._specs_by_symbol[s] for s in canonical_symbols if s in self._specs_by_symbol}

    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        return None  # quotes are pushed in by the session's market-data feed

    async def unsubscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        return None

    def last_quote(self, instrument_id: str) -> Quote | None:
        return self._quotes.get(instrument_id)

    async def on_market_quote(self, canonical_symbol: str, source: Quote) -> Quote | None:
        """Feed one source quote (from the read-only market data) into the
        simulator; returns the re-keyed quote used for execution."""
        iid = self._symbol_to_id.get(canonical_symbol)
        if iid is None:
            return None
        q = replace(source, instrument_id=iid)
        await self.on_quote(q)
        return q

    async def on_quote(self, quote: Quote) -> None:
        if self._now is None or quote.time > self._now:
            self._now = quote.time
        if self.created_at is None:
            self.created_at = quote.time
        self._quotes[quote.instrument_id] = quote
        await self._process_orders(quote)
        await self._process_protection(quote)
        await self._process_financing(quote)

    # ------------------------------------------------------------------ orders
    async def place_order(self, request: OrderRequest) -> OrderResult:
        now = self._now or request.created_at
        spec = self._specs.get(request.instrument_id)
        if request.intent is not OrderIntent.OPEN:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED,
                               received_at=now, error_code="CLOSE_REQUIRES_POSITION_CLOSE", sent_to_broker=False)
        if spec is None:
            return self._reject(request, now, "UNKNOWN_INSTRUMENT")
        if request.order_type is not OrderType.MARKET:
            return self._reject(request, now, "ORDER_TYPE_UNSUPPORTED")
        if request.direction is Direction.SHORT and not spec.short_selling_allowed:
            return self._reject(request, now, "SHORT_NOT_ALLOWED")
        if request.quantity < spec.min_quantity:
            return self._reject(request, now, "BELOW_MINIMUM_VOLUME")
        if self._rng.random() < float(self._policy.reject_probability):
            return self._reject(request, now, "SIMULATED_REJECT")
        oid = self._id("o")
        order = _Order(order_id=oid, kind=OrderIntent.OPEN, spec=spec, direction=request.direction,
                       quantity=request.quantity, created_at=request.created_at,
                       expires_at=request.expires_at or (request.created_at + DEFAULT_ORDER_LIFETIME),
                       client_order_id=request.client_order_id, label=request.label, protection=request.protection)
        self._orders[oid] = order
        self._record_order(order, now)
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.ORDER_ACCEPTED, account_id=self._ref.account_id,
                                        occurred_at=now, client_order_id=request.client_order_id, order_id=oid,
                                        order=self._order_info(order, now), raw_type="SIM_ACCEPTED"))
        return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.ACCEPTED, received_at=now,
                           broker_order_id=oid)

    def _reject(self, request: OrderRequest, now: datetime, code: str) -> OrderResult:
        return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                           error_code=code, error_message=f"simulator rejected: {code}")

    async def amend_order(self, order_id: str, *, limit_price=None, stop_price=None, quantity=None,
                          expires_at=None) -> OrderResult:
        raise CapabilityUnavailableError("the simulator supports MARKET orders only")

    async def amend_protection(self, position_id: str, protection: ProtectionAmendment) -> OrderResult:
        now = self._now or datetime.now(timezone.utc)
        pos = self._positions.get(position_id)
        if pos is None:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="POSITION_NOT_FOUND")
        pos.stop_loss = protection.stop_loss
        if protection.clear_take_profit:
            pos.take_profit = None
        elif protection.take_profit is not None:
            pos.take_profit = protection.take_profit
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.PROTECTION_CHANGED, account_id=self._ref.account_id,
                                        occurred_at=now, position=self._pos_info(pos), raw_type="SIM_PROTECTION"))
        return OrderResult(client_order_id=None, outcome=OrderOutcome.ACCEPTED, received_at=now, position_id=position_id,
                           stop_loss=pos.stop_loss, take_profit=pos.take_profit, protection_confirmed=True)

    async def cancel_order(self, order_id: str) -> OrderResult:
        now = self._now or datetime.now(timezone.utc)
        o = self._orders.get(order_id)
        if o is None or o.status is not OrderHistoryStatus.ACCEPTED:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               broker_order_id=order_id, error_code="ORDER_NOT_CANCELLABLE")
        o.status = OrderHistoryStatus.CANCELLED
        self._orders.pop(order_id, None)
        self._record_order(o, now)
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCELLED, account_id=self._ref.account_id,
                                        occurred_at=now, client_order_id=o.client_order_id, order_id=order_id,
                                        order=self._order_info(o, now), raw_type="SIM_CANCELLED"))
        return OrderResult(client_order_id=o.client_order_id, outcome=OrderOutcome.CANCELLED, received_at=now,
                           broker_order_id=order_id)

    async def close_position(self, position_id: str, quantity: Decimal, *, expected_position_quantity: Decimal,
                             local_ref: str) -> OrderResult:
        now = self._now or datetime.now(timezone.utc)
        pos = self._positions.get(position_id)
        if pos is None:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="POSITION_NOT_FOUND", position_id=position_id)
        if pos.quantity != expected_position_quantity:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=REJECT_POSITION_QUANTITY_CHANGED, sent_to_broker=False, position_id=position_id)
        if quantity <= 0 or quantity > pos.quantity:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="INVALID_CLOSE_QUANTITY", sent_to_broker=False, position_id=position_id)
        if any(o.position_id == position_id and o.kind is OrderIntent.CLOSE for o in self._orders.values()):
            return OrderResult(client_order_id=None, outcome=OrderOutcome.ACCEPTED, received_at=now,
                               position_id=position_id)  # already closing: idempotent
        oid = self._id("c")
        o = _Order(order_id=oid, kind=OrderIntent.CLOSE, spec=pos.spec, direction=pos.direction, quantity=quantity,
                   created_at=now, expires_at=now + timedelta(days=30), position_id=position_id, label=pos.label)
        self._orders[oid] = o
        pos.closing = True
        self._record_order(o, now)
        return OrderResult(client_order_id=None, outcome=OrderOutcome.ACCEPTED, received_at=now, broker_order_id=oid,
                           position_id=position_id)

    # ------------------------------------------------------------- matching
    def _market_open(self, iid: str, at: datetime) -> bool:
        return self._calendars[iid].is_open(at)

    def _top_of_book(self, quote: Quote, direction: Direction, opening: bool) -> Decimal | None:
        buying = (direction is Direction.LONG) == opening
        size = quote.ask_size if buying else quote.bid_size
        return size if size is not None else self._policy.default_top_of_book_units

    def _slip(self, price: Decimal, adverse_up: bool, spec: InstrumentSpec) -> Decimal:
        if self._policy.slippage_bps <= 0:
            return price
        slip = price * self._policy.slippage_bps / Decimal(10_000)
        p = price + slip if adverse_up else price - slip
        return p.quantize(spec.price_tick)

    async def _process_orders(self, quote: Quote) -> None:
        latency = timedelta(milliseconds=self._policy.latency_ms)
        for oid in [k for k, o in self._orders.items() if o.spec.broker_instrument_id == quote.instrument_id]:
            o = self._orders.get(oid)
            if o is None:
                continue
            if quote.time < o.created_at + latency:
                continue  # rule 1: no look-ahead fills
            if o.kind is OrderIntent.OPEN and quote.time > o.expires_at:
                await self._expire(o, quote.time)
                continue
            if not self._market_open(quote.instrument_id, quote.time):
                continue
            opening = o.kind is OrderIntent.OPEN
            remaining = o.quantity - o.filled
            available = self._top_of_book(quote, o.direction, opening)
            fill_qty = remaining
            if self._policy.partial_fill_when_exceeds_top_of_book and available is not None and available < remaining:
                fill_qty = (available // o.spec.quantity_step) * o.spec.quantity_step
                if fill_qty <= 0:
                    continue
            if opening:
                await self._fill_open(o, quote, fill_qty)
            else:
                await self._fill_close(o, quote, fill_qty, reason="CLOSE")

    async def _expire(self, o: _Order, at: datetime) -> None:
        o.status = OrderHistoryStatus.EXPIRED
        self._orders.pop(o.order_id, None)
        self._record_order(o, at)
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.ORDER_EXPIRED, account_id=self._ref.account_id,
                                        occurred_at=at, client_order_id=o.client_order_id, order_id=o.order_id,
                                        order=self._order_info(o, at), raw_type="SIM_EXPIRED"))

    def _commission(self, spec: InstrumentSpec, qty: Decimal, price: Decimal) -> Money:
        try:
            return commission_per_fill(spec, qty, price, self._ccy, self._converter)
        except (ConversionUnavailableError, CapabilityUnavailableError):
            return Money.zero(self._ccy)

    async def _fill_open(self, o: _Order, quote: Quote, qty: Decimal) -> None:
        spec = o.spec
        price = self._slip(quote.entry_price(o.direction), o.direction is Direction.LONG, spec)
        at = quote.time
        pid = self._id("p")
        pos = _Position(position_id=pid, spec=spec, direction=o.direction, quantity=qty, entry_price=price,
                        opened_at=at, client_order_id=o.client_order_id, label=o.label, last_rollover=at,
                        opening_qty=qty, financing=Money.zero(self._ccy))
        p = o.protection
        if p is not None:
            sign = 1 if o.direction is Direction.LONG else -1
            if getattr(p, "stop_loss_distance", None) is not None:
                pos.stop_loss = (price - sign * p.stop_loss_distance).quantize(spec.price_tick)
            elif getattr(p, "stop_loss", None) is not None:
                pos.stop_loss = p.stop_loss
            if getattr(p, "take_profit_distance", None) is not None:
                pos.take_profit = (price + sign * p.take_profit_distance).quantize(spec.price_tick)
            elif getattr(p, "take_profit", None) is not None:
                pos.take_profit = p.take_profit
        self._positions[pid] = pos
        commission = self._commission(spec, qty, price)
        self._balance = self._balance - commission
        if spec.market_type is MarketType.CRYPTO_SPOT:
            self._spot_quote_cash = self._spot_quote_cash - Money(qty * price, self._ccy) - commission
        o.filled += qty
        full = o.filled >= o.quantity
        o.status = OrderHistoryStatus.FILLED if full else OrderHistoryStatus.ACCEPTED
        deal = DealInfo(
            deal_id=self._id("d"), order_id=o.order_id, position_id=pid, account_id=self._ref.account_id,
            instrument_id=spec.broker_instrument_id, canonical_symbol=spec.canonical_symbol, direction=o.direction,
            side=_ENTRY_SIDE[o.direction], is_closing=False, status=DealStatus.FILLED if full else DealStatus.PARTIALLY_FILLED,
            quantity=qty, execution_price=price, executed_at=at, requested_quantity=o.quantity,
            commission=commission if commission.amount else None, client_order_id=o.client_order_id, label=o.label,
            pnl_basis=PnLBasis.GROSS,
        )
        self._book.deals.append(deal)
        self._record_order(o, at)
        await self._emit(ExecutionEvent(
            kind=ExecutionEventKind.ORDER_FILLED if full else ExecutionEventKind.ORDER_PARTIALLY_FILLED,
            account_id=self._ref.account_id, occurred_at=at, client_order_id=o.client_order_id, order_id=o.order_id,
            position=self._pos_info(pos), deal=deal, order=self._order_info(o, at), raw_type="SIM_FILL"))
        if not full:
            # IOC: the unfilled remainder is cancelled (rule 4)
            o.status = OrderHistoryStatus.CANCELLED
            self._orders.pop(o.order_id, None)
            self._record_order(o, at)
            await self._emit(ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCELLED, account_id=self._ref.account_id,
                                            occurred_at=at, client_order_id=o.client_order_id, order_id=o.order_id,
                                            order=self._order_info(o, at), raw_type="SIM_IOC_REMAINDER"))
        else:
            self._orders.pop(o.order_id, None)

    async def _fill_close(self, o: _Order, quote: Quote, qty: Decimal, *, reason: str,
                          price_override: Decimal | None = None, stop_out: bool = False) -> None:
        pos = self._positions.get(o.position_id or "")
        if pos is None:
            self._orders.pop(o.order_id, None)
            return
        spec = pos.spec
        qty = min(qty, pos.quantity)
        price = price_override if price_override is not None else self._slip(
            quote.exit_price(pos.direction), pos.direction is Direction.SHORT, spec)
        at = quote.time
        sign = 1 if pos.direction is Direction.LONG else -1
        move = Money(qty * (price - pos.entry_price) * sign, spec.quote_currency)
        purpose = ConversionPurpose.VALUATION_LONG if pos.direction is Direction.LONG else ConversionPurpose.VALUATION_SHORT
        try:
            gross = self._converter.convert(move, self._ccy, purpose)
        except ConversionUnavailableError:
            gross = Money(move.amount, self._ccy) if spec.quote_currency == self._ccy else Money.zero(self._ccy)
        commission = self._commission(spec, qty, price)
        self._balance = self._balance + gross - commission
        if spec.market_type is MarketType.CRYPTO_SPOT:
            self._spot_quote_cash = self._spot_quote_cash + Money(qty * price, self._ccy) - commission
        pos.quantity -= qty
        o.filled += qty
        full_close = pos.quantity <= 0
        deal = DealInfo(
            deal_id=self._id("d"), order_id=o.order_id, position_id=pos.position_id, account_id=self._ref.account_id,
            instrument_id=spec.broker_instrument_id, canonical_symbol=spec.canonical_symbol, direction=pos.direction,
            side=_EXIT_SIDE[pos.direction], is_closing=True, status=DealStatus.FILLED, quantity=qty,
            execution_price=price, executed_at=at, requested_quantity=o.quantity,
            commission=commission if commission.amount else None, broker_reported_pnl=gross, pnl_basis=PnLBasis.GROSS,
            closed_portion_financing=pos.financing if full_close else None, client_order_id=pos.client_order_id,
            label=pos.label, is_stop_out=stop_out,
        )
        self._book.deals.append(deal)
        o.status = OrderHistoryStatus.FILLED
        self._orders.pop(o.order_id, None)
        self._record_order(o, at)
        if full_close:
            self._positions.pop(pos.position_id, None)
        else:
            pos.closing = False
        info = self._pos_info(pos, closed=full_close)
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.ORDER_FILLED, account_id=self._ref.account_id,
                                        occurred_at=at, order_id=o.order_id, position=info, deal=deal,
                                        order=self._order_info(o, at), raw_type=f"SIM_{reason}",
                                        is_server_event=reason != "CLOSE"))
        if full_close:
            await self._emit(ExecutionEvent(kind=ExecutionEventKind.POSITION_CLOSED, account_id=self._ref.account_id,
                                            occurred_at=at, position=info, raw_type=f"SIM_{reason}_POSITION_CLOSED",
                                            is_server_event=reason != "CLOSE"))

    async def _process_protection(self, quote: Quote) -> None:
        for pos in [p for p in self._positions.values() if p.spec.broker_instrument_id == quote.instrument_id]:
            if not self._market_open(quote.instrument_id, quote.time):
                continue
            long = pos.direction is Direction.LONG
            exec_px = quote.exit_price(pos.direction)
            sl_hit = pos.stop_loss is not None and (exec_px <= pos.stop_loss if long else exec_px >= pos.stop_loss)
            tp_hit = pos.take_profit is not None and (exec_px > pos.take_profit if long else exec_px < pos.take_profit)
            if not (sl_hit or tp_hit):
                continue
            o = _Order(order_id=self._id("s" if sl_hit else "t"), kind=OrderIntent.CLOSE, spec=pos.spec,
                       direction=pos.direction, quantity=pos.quantity, created_at=quote.time, expires_at=quote.time,
                       position_id=pos.position_id, label=pos.label)
            self._record_order(o, quote.time)
            if sl_hit:  # stop first on ambiguity; fills at the executable price (beyond the stop on a gap)
                await self._fill_close(o, quote, pos.quantity, reason="STOP_LOSS", price_override=exec_px, stop_out=False)
            else:
                await self._fill_close(o, quote, pos.quantity, reason="TAKE_PROFIT", price_override=pos.take_profit)

    async def _process_financing(self, quote: Quote) -> None:
        for pos in list(self._positions.values()):
            fin = pos.spec.financing
            if fin.financing_type in (FinancingType.NONE, FinancingType.UNKNOWN) or fin.rollover_time_utc_minutes is None:
                continue
            last = pos.last_rollover or pos.opened_at
            now = quote.time
            day = last.date()
            while True:
                roll = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(
                    minutes=fin.rollover_time_utc_minutes)
                if roll <= last:
                    day = day + timedelta(days=1)
                    continue
                if roll > now:
                    break
                await self._charge_rollover(pos, roll)
                pos.last_rollover = roll
                last = roll
                day = day + timedelta(days=1)

    async def _charge_rollover(self, pos: _Position, at: datetime) -> None:
        fin = pos.spec.financing
        rate = fin.long_rate if pos.direction is Direction.LONG else fin.short_rate
        mult = 3 if fin.triple_charge_weekday is not None and at.weekday() == fin.triple_charge_weekday else 1
        if fin.financing_type is FinancingType.PIPS and pos.spec.pip_size is not None:
            amount_quote = rate * pos.spec.pip_size * pos.quantity * mult
        elif fin.financing_type is FinancingType.ANNUAL_PERCENTAGE:
            amount_quote = pos.quantity * pos.entry_price * rate / Decimal(100) / Decimal(360) * mult
        else:
            return
        try:
            credit = self._converter.convert(Money(amount_quote, pos.spec.quote_currency), self._ccy,
                                             ConversionPurpose.RISK)
        except ConversionUnavailableError:
            return
        charge = -credit  # positive rate = credit to the account; costs are positive charges
        pos.financing = (pos.financing or Money.zero(self._ccy)) + charge
        self._balance = self._balance - charge
        await self._emit(ExecutionEvent(kind=ExecutionEventKind.FINANCING_CHARGED, account_id=self._ref.account_id,
                                        occurred_at=at, position=self._pos_info(pos), raw_type="SIM_ROLLOVER"))

    # ------------------------------------------------------------------ views
    def _pos_info(self, pos: _Position, *, closed: bool = False) -> PositionInfo:
        q = self._quotes.get(pos.spec.broker_instrument_id)
        unreal = None
        if q is not None and not closed:
            sign = 1 if pos.direction is Direction.LONG else -1
            try:
                unreal = self._converter.convert(
                    Money(pos.quantity * (q.exit_price(pos.direction) - pos.entry_price) * sign, pos.spec.quote_currency),
                    self._ccy, ConversionPurpose.VALUATION_LONG if sign > 0 else ConversionPurpose.VALUATION_SHORT)
            except ConversionUnavailableError:
                unreal = None
        margin = None
        if pos.spec.margin is not None and not closed:
            try:
                margin = self._margin.initial_margin(pos.spec, pos.direction, pos.quantity, pos.entry_price, self._ccy,
                                                     self._converter)
            except ConversionUnavailableError:
                margin = None
        return PositionInfo(
            position_id=pos.position_id, account_id=self._ref.account_id, instrument_id=pos.spec.broker_instrument_id,
            canonical_symbol=pos.spec.canonical_symbol, direction=pos.direction,
            quantity=pos.opening_qty if closed else pos.quantity, entry_price=pos.entry_price, opened_at=pos.opened_at,
            status=PositionStatus.CLOSED if closed else PositionStatus.OPEN, client_order_id=pos.client_order_id,
            label=pos.label, stop_loss=pos.stop_loss, take_profit=pos.take_profit, accrued_financing=pos.financing,
            used_margin=margin, broker_unrealized_pnl=unreal, broker_pnl_basis=PnLBasis.GROSS,
        )

    def _order_info(self, o: _Order, at: datetime) -> OrderHistoryInfo:
        return OrderHistoryInfo(
            order_id=o.order_id, account_id=self._ref.account_id, instrument_id=o.spec.broker_instrument_id,
            status=o.status, updated_at=at, client_order_id=o.client_order_id, label=o.label, position_id=o.position_id,
            direction=o.direction, order_type=o.order_type, requested_quantity=o.quantity, executed_quantity=o.filled,
            closing_order=o.kind is OrderIntent.CLOSE, created_at=o.created_at,
        )

    def _record_order(self, o: _Order, at: datetime) -> None:
        self._book.orders = [x for x in self._book.orders if x.order_id != o.order_id]
        self._book.orders.append(self._order_info(o, at))

    # ------------------------------------------------------------ account state
    async def account_snapshot(self) -> AccountSnapshot:
        now = self._now or datetime.now(timezone.utc)
        unreal = Money.zero(self._ccy)
        margin = Money.zero(self._ccy)
        complete = True
        for pos in self._positions.values():
            info = self._pos_info(pos)
            if info.broker_unrealized_pnl is None:
                complete = False
            else:
                unreal = unreal + info.broker_unrealized_pnl
            if info.used_margin is not None:
                margin = margin + info.used_margin
        equity = self._balance + unreal if complete else None
        src = FigureSource.REPORTED if complete else FigureSource.UNAVAILABLE
        return AccountSnapshot(
            provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED, account_id=self._ref.account_id,
            currency=self._ccy, cash_balance=self._balance, equity=equity, margin_used=margin if complete else None,
            free_margin=(equity - margin) if equity is not None else None, as_of=now, equity_source=src,
            margin_used_source=src, free_margin_source=src,
        )

    async def expected_margin(self, instrument_id: str, direction: Direction,
                              quantities: Sequence[Decimal]) -> dict[Decimal, Money]:
        spec = self._specs[instrument_id]
        q = self._quotes.get(instrument_id)
        if q is None or spec.margin is None:
            raise CapabilityUnavailableError("no margin quote available")
        out = {}
        for qty in quantities:
            m = self._margin.initial_margin(spec, direction, qty, q.entry_price(direction), self._ccy, self._converter)
            if m is not None:
                out[qty] = m
        return out

    async def open_positions(self) -> Sequence[PositionInfo]:
        return [self._pos_info(p) for p in self._positions.values()]

    async def pending_orders(self) -> Sequence[PendingOrderInfo]:
        return [PendingOrderInfo(order_id=o.order_id, account_id=self._ref.account_id,
                                 instrument_id=o.spec.broker_instrument_id, direction=o.direction, intent=o.kind,
                                 order_type=o.order_type, quantity=o.quantity - o.filled, created_at=o.created_at,
                                 client_order_id=o.client_order_id, label=o.label, position_id=o.position_id)
                for o in self._orders.values()]

    async def deals(self, start: datetime, end: datetime) -> Sequence[DealInfo]:
        return [d for d in self._book.deals if start <= d.executed_at < end]

    async def find_order(self, client_order_id: str, since: datetime) -> OrderHistoryInfo | None:
        for o in self._book.orders:
            if o.client_order_id == client_order_id:
                return o
        return None

    async def reconcile(self, history_since: datetime | None) -> ReconciliationSnapshot:
        now = self._now or datetime.now(timezone.utc)
        start = history_since or (self.created_at or now) - timedelta(seconds=1)
        return ReconciliationSnapshot(
            account_id=self._ref.account_id, taken_at=now + timedelta(microseconds=1),
            positions=tuple(await self.open_positions()), pending_orders=tuple(await self.pending_orders()),
            deals_since=tuple(d for d in self._book.deals if d.executed_at >= start), deals_window_start=start,
            orders_since=tuple(self._book.orders), orders_window_start=min(start, self.created_at or start),
            complete=True,
        )

    # ------------------------------------------------------- test/fault hooks
    def force_quantity(self, position_id: str, quantity: Decimal) -> None:
        """Fault injection: simulate an external change of position size."""
        self._positions[position_id].quantity = quantity

    def drop_protection(self, position_id: str) -> None:
        """Fault injection: simulate a fill whose stop did not attach (S7)."""
        self._positions[position_id].stop_loss = None

