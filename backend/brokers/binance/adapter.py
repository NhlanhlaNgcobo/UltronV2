"""Binance spot adapter - Spot Testnet (DEMO) only (user request, 2026-11-30).

Facts used (verified against developers.binance.com on 2026-11-30; see
``docs/research/binance-spot.md``):

* REST base ``https://testnet.binance.vision`` (DEMO). The live host is never
  contacted: LIVE raises ``LiveTradingDisabledError`` before any socket opens.
* SIGNED requests: HMAC-SHA256 (hex) over the **percent-encoded** query string,
  header ``X-MBX-APIKEY``, ``timestamp`` + ``recvWindow`` (<= 60000).
* MARKET orders with ``quantity``; ``newClientOrderId`` = our session-tagged id;
  ``newOrderRespType=FULL`` returns fills with commission and asset.
* The REST listenKey user-data stream was removed on 2026-02-20; this adapter
  therefore **polls** ``GET /api/v3/order`` and ``/api/v3/myTrades`` for
  session orders (reconciliation-first design, no lost events possible).
* ``-1007`` TIMEOUT = send status unknown -> outcome UNKNOWN (never resent;
  reconcile by ``origClientOrderId``). ``-2013`` = no such order.
* 429/418 carry ``Retry-After``; the adapter backs off and reports it.

Spot semantics (original crypto baseline): long-only, unleveraged, no margin.
There are no exchange "positions": each filled BUY is tracked as a session
position (``position_id`` = its client order id); ``close_position`` sells
that quantity (a position-specific close; never a generic opposite order on
someone else's holdings). Protection: after each fill the engine calls
``amend_protection``; the adapter places an exchange-resident ``STOP_LOSS``
SELL order (broker-native, rests at Binance) and replaces it on amendment.
A commission paid in the base asset reduces the sellable quantity.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time as _time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from backend.brokers.base import (
    AccountSnapshot,
    AdapterAvailability,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerAdapter,
    BrokerCapabilities,
    BrokerEventHandler,
    CommissionRule,
    DealInfo,
    ExecutionEvent,
    FinancingRule,
    InstrumentSpec,
    OrderHistoryInfo,
    OrderRequest,
    OrderResult,
    PendingOrderInfo,
    PositionInfo,
    ProtectionAmendment,
    ProtectionCapabilities,
    Quote,
    QuoteEvent,
    REJECT_POSITION_QUANTITY_CHANGED,
    ReconciliationSnapshot,
    StopDistanceRule,
    TradingScheduleSpec,
)
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    CommissionType,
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
    StopDistanceUnit,
    TradingAvailability,
    VolumeStepOrigin,
)
from backend.core.errors import BrokerEnvironmentError, BrokerUnavailableError, CapabilityUnavailableError, LiveTradingDisabledError
from backend.core.money import Money
from backend.core.safety import assert_environment_permitted
from backend.security.secrets import Secret

__all__ = ["BinanceSpotAdapter", "BinanceAccount", "TESTNET_REST", "ALLOWED_HOSTS"]

TESTNET_REST = "https://testnet.binance.vision"
ALLOWED_HOSTS = frozenset({"testnet.binance.vision", "api1.testnet.binance.vision"})
_CANONICAL = {"BTCUSDT": "BTCUSDT", "ETHUSDT": "ETHUSDT"}
_STATUS = {"NEW": OrderHistoryStatus.ACCEPTED, "PARTIALLY_FILLED": OrderHistoryStatus.ACCEPTED,
           "FILLED": OrderHistoryStatus.FILLED, "CANCELED": OrderHistoryStatus.CANCELLED,
           "PENDING_CANCEL": OrderHistoryStatus.ACCEPTED, "REJECTED": OrderHistoryStatus.REJECTED,
           "EXPIRED": OrderHistoryStatus.EXPIRED, "EXPIRED_IN_MATCH": OrderHistoryStatus.EXPIRED}


class BinanceApiError(Exception):
    def __init__(self, status: int, code: int | None, msg: str, retry_after: int | None = None) -> None:
        super().__init__(f"HTTP {status} code {code}: {msg}")
        self.status, self.code, self.msg, self.retry_after = status, code, msg, retry_after


def _utc_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


class _Rest:
    """Minimal signed REST client. Secrets are revealed only to build the
    signature/header and never logged; errors never include them."""

    def __init__(self, base: str, api_key: Secret, api_secret: Secret, transport: httpx.AsyncBaseTransport | None) -> None:
        host = httpx.URL(base).host
        if host not in ALLOWED_HOSTS:
            raise BrokerEnvironmentError(f"host {host} is not an allowed Binance testnet host")
        self._client = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(10.0), transport=transport)
        self._key, self._secret = api_key, api_secret
        self.offset_ms = 0
        self.blocked_until = 0.0

    async def close(self) -> None:
        await self._client.aclose()

    def _sign(self, params: dict[str, Any]) -> str:
        qs = urlencode(params, quote_via=quote)  # percent-encoded payload (signing rule since 2026-01)
        sig = hmac.new(self._secret.reveal().encode(), qs.encode(), hashlib.sha256).hexdigest()
        return f"{qs}&signature={sig}"

    async def request(self, method: str, path: str, params: dict[str, Any] | None = None, *, signed: bool = False) -> Any:
        if _time.monotonic() < self.blocked_until:
            raise BinanceApiError(429, None, "rate limited (local backoff)", int(self.blocked_until - _time.monotonic()) + 1)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {}
        if signed:
            params["timestamp"] = int(_time.time() * 1000) + self.offset_ms
            params.setdefault("recvWindow", 5000)
            query = self._sign(params)
            headers["X-MBX-APIKEY"] = self._key.reveal()
        else:
            query = urlencode(params, quote_via=quote)
        url = f"{path}?{query}" if query else path
        r = await self._client.request(method, url, headers=headers)
        if r.status_code in (429, 418):
            ra = int(r.headers.get("Retry-After", "60"))
            self.blocked_until = _time.monotonic() + ra
            raise BinanceApiError(r.status_code, None, "rate limited", ra)
        data = r.json() if r.content else None
        if r.status_code >= 400:
            code = data.get("code") if isinstance(data, dict) else None
            msg = data.get("msg", "") if isinstance(data, dict) else r.text[:200]
            raise BinanceApiError(r.status_code, code, msg)
        return data


@dataclass
class _Pos:
    position_id: str  # client order id of the entry BUY
    symbol: str
    quantity: Decimal  # sellable base quantity (after base-asset commission)
    entry_price: Decimal
    opened_at: datetime
    label: str | None
    stop_order_id: str | None = None
    stop_price: Decimal | None = None
    closing_coid: str | None = None


@dataclass
class _State:
    positions: dict[str, _Pos] = field(default_factory=dict)
    orders: dict[str, OrderHistoryInfo] = field(default_factory=dict)  # by client order id
    deals: dict[str, DealInfo] = field(default_factory=dict)  # by deal id
    tracked: dict[str, tuple[str, OrderIntent, str | None]] = field(default_factory=dict)  # coid -> (symbol, intent, pos)


class BinanceAccount(BrokerAccountSession):
    def __init__(self, adapter: "BinanceSpotAdapter", account_id: str) -> None:
        self._ad = adapter
        self._ref = BrokerAccountRef(
            provider=Provider.BINANCE, environment=adapter.environment, account_id=account_id,
            display_name="Binance Spot Testnet", supported_markets=frozenset({MarketType.CRYPTO_SPOT}),
            broker_name="Binance Spot Testnet", currency="USDT", can_trade=True, selectable=True)
        self._specs: dict[str, InstrumentSpec] = {}
        self._quotes: dict[str, Quote] = {}
        self._subscribed: set[str] = set()
        self._st = _State()
        self._fees: dict[str, Decimal] = {}

    @property
    def account(self) -> BrokerAccountRef:
        return self._ref

    @property
    def rest(self) -> _Rest:
        return self._ad.rest

    async def _emit(self, ev) -> None:
        if self._ad.handler is not None:
            await self._ad.handler(ev)

    # ----------------------------------------------------------- metadata
    async def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            provider=Provider.BINANCE, environment=self._ref.environment, account_id=self._ref.account_id,
            supported_markets=frozenset({MarketType.CRYPTO_SPOT}), supported_order_types=frozenset({OrderType.MARKET}),
            long_supported=True, short_supported=False, position_mode=AccountPositionMode.SPOT_WALLET,
            position_specific_close=True,
            protection=ProtectionCapabilities(attached_stop_loss_on_market=False, attached_take_profit_on_market=False,
                                              relative_protection_only_on_market=False, amend_position_protection=True),
            trading_permitted=True, broker_pnl_basis=PnLBasis.UNKNOWN, account_currency="USDT",
            notes=("protective stops are exchange-resident STOP_LOSS orders placed right after each fill",))

    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        wanted = [s for s in canonical_symbols if s in _CANONICAL]
        missing = [s for s in wanted if s not in self._specs]
        if missing:
            info = await self.rest.request("GET", "/api/v3/exchangeInfo", {"symbols": "[" + ",".join(
                f'"{_CANONICAL[s]}"' for s in missing) + "]"})
            try:
                acct = await self.rest.request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
                taker = Decimal(str(acct.get("commissionRates", {}).get("taker", "0.001")))
            except BinanceApiError:
                taker = Decimal("0.001")
            for s in info.get("symbols", []):
                self._specs[s["symbol"]] = self._spec_from(s, taker)
        return {s: self._specs[_CANONICAL[s]] for s in wanted if _CANONICAL[s] in self._specs}

    def _spec_from(self, s: dict, taker: Decimal) -> InstrumentSpec:
        f = {x["filterType"]: x for x in s.get("filters", [])}
        lot = f.get("MARKET_LOT_SIZE") or f.get("LOT_SIZE") or {}
        if Decimal(lot.get("stepSize", "0") or "0") == 0:
            lot = f.get("LOT_SIZE", {})
        tick = Decimal(f.get("PRICE_FILTER", {}).get("tickSize", "0.01"))
        digits = max(0, -tick.normalize().as_tuple().exponent)
        notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
        self._min_notional = Decimal(notional.get("minNotional", "0"))
        step = Decimal(lot.get("stepSize", "0.00001")).normalize()
        tradable = s.get("status") == "TRADING" and s.get("isSpotTradingAllowed", True)
        sym = s["symbol"]
        return InstrumentSpec(
            provider=Provider.BINANCE, environment=self._ref.environment, account_id=self._ref.account_id,
            broker_instrument_id=sym, broker_symbol=sym, canonical_symbol=sym, market_type=MarketType.CRYPTO_SPOT,
            base_currency=s["baseAsset"], quote_currency=s["quoteAsset"], price_digits=digits, pip_size=None,
            contract_size=Decimal(1), min_quantity=max(Decimal(lot.get("minQty", "0.00001")), step),
            max_quantity=Decimal(lot["maxQty"]) if lot.get("maxQty") else None, quantity_step=step,
            step_origin=VolumeStepOrigin.ZERO,
            trading_availability=TradingAvailability.ENABLED if tradable else TradingAvailability.DISABLED,
            short_selling_allowed=False, schedule=TradingScheduleSpec(timezone="UTC", always_open=True),
            commission=CommissionRule(commission_type=CommissionType.PERCENTAGE_OF_VALUE, rate=taker),
            financing=FinancingRule(financing_type=FinancingType.NONE), margin=None,
            stop_distance=StopDistanceRule(min_stop_loss_distance=tick, min_take_profit_distance=tick,
                                           unit=StopDistanceUnit.PRICE, verified=True),
            as_of=datetime.now(timezone.utc))

    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        self._subscribed.update(instrument_ids)
        await self.poll_quotes()

    async def unsubscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        self._subscribed.difference_update(instrument_ids)

    async def poll_quotes(self) -> None:
        if not self._subscribed:
            return
        syms = "[" + ",".join(f'"{s}"' for s in sorted(self._subscribed)) + "]"
        data = await self.rest.request("GET", "/api/v3/ticker/bookTicker", {"symbols": syms})
        now = datetime.now(timezone.utc)
        for t in data if isinstance(data, list) else [data]:
            bid, ask = Decimal(t["bidPrice"]), Decimal(t["askPrice"])
            if bid <= 0 or ask < bid:
                continue
            q = Quote(instrument_id=t["symbol"], bid=bid, ask=ask, time=now, received_at=now,
                      bid_size=Decimal(t["bidQty"]), ask_size=Decimal(t["askQty"]))
            self._quotes[t["symbol"]] = q
            await self._emit(QuoteEvent(account_id=self._ref.account_id, quote=q))

    async def tick(self, now: datetime) -> None:
        """Called every worker cycle: refresh quotes and poll session orders."""
        try:
            await self.poll_quotes()
        except (BinanceApiError, httpx.HTTPError):
            return
        await self._poll_orders()

    def last_quote(self, instrument_id: str) -> Quote | None:
        return self._quotes.get(instrument_id)

    async def account_snapshot(self) -> AccountSnapshot:
        acct = await self.rest.request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
        bal = {b["asset"]: Decimal(b["free"]) + Decimal(b["locked"]) for b in acct.get("balances", [])}
        usdt = Money(bal.get("USDT", Decimal(0)), "USDT")
        return AccountSnapshot(provider=Provider.BINANCE, environment=self._ref.environment,
                               account_id=self._ref.account_id, currency="USDT", cash_balance=usdt, equity=None,
                               margin_used=None, free_margin=None, as_of=datetime.now(timezone.utc),
                               asset_balances=bal)

    async def expected_margin(self, instrument_id, direction, quantities):
        raise CapabilityUnavailableError("spot is unleveraged: no margin")

    # -------------------------------------------------------------- trading
    def _qty(self, symbol: str, q: Decimal) -> Decimal:
        spec = self._specs[symbol]
        return (q / spec.quantity_step).to_integral_value(rounding=ROUND_DOWN) * spec.quantity_step

    async def place_order(self, request: OrderRequest) -> OrderResult:
        now = datetime.now(timezone.utc)
        if request.intent is not OrderIntent.OPEN or request.direction is not Direction.LONG:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="SPOT_LONG_ONLY", sent_to_broker=False)
        if request.order_type is not OrderType.MARKET:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="ORDER_TYPE_UNSUPPORTED", sent_to_broker=False)
        sym = request.instrument_id
        self._st.tracked[request.client_order_id] = (sym, OrderIntent.OPEN, None)
        try:
            data = await self.rest.request("POST", "/api/v3/order", {
                "symbol": sym, "side": "BUY", "type": "MARKET", "quantity": str(self._qty(sym, request.quantity)),
                "newClientOrderId": request.client_order_id, "newOrderRespType": "FULL"}, signed=True)
        except BinanceApiError as exc:
            if exc.code == -1007 or exc.status >= 500:
                return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.UNKNOWN,
                                   received_at=now, error_code="TIMEOUT", error_message=exc.msg)
            if exc.status in (429, 418):
                return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED,
                                   received_at=now, error_code="RATE_LIMITED", retry_after_seconds=exc.retry_after,
                                   sent_to_broker=False)
            self._st.tracked.pop(request.client_order_id, None)
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=f"BINANCE_{exc.code}", error_message=exc.msg)
        except httpx.HTTPError as exc:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.UNKNOWN, received_at=now,
                               error_code="TRANSPORT", error_message=type(exc).__name__)
        await self._apply_order(data, label=request.label)
        pos = self._st.positions.get(request.client_order_id)
        return OrderResult(client_order_id=request.client_order_id,
                           outcome=OrderOutcome.FILLED if data.get("status") == "FILLED" else OrderOutcome.ACCEPTED,
                           received_at=now, broker_order_id=str(data.get("orderId")),
                           position_id=pos.position_id if pos else None,
                           filled_quantity=Decimal(data.get("executedQty", "0")),
                           average_fill_price=pos.entry_price if pos else None)

    async def _apply_order(self, o: dict, *, label: str | None = None) -> None:
        """Translate a Binance order (FULL response or polled) into events."""
        coid = o.get("clientOrderId") or o.get("origClientOrderId")
        sym = o["symbol"]
        status = _STATUS.get(o.get("status", ""), OrderHistoryStatus.UNKNOWN)
        tracked = self._st.tracked.get(coid, (sym, OrderIntent.OPEN if o.get("side") == "BUY" else OrderIntent.CLOSE, None))
        intent, pos_id = tracked[1], tracked[2]
        executed = Decimal(o.get("executedQty", "0"))
        t = o.get("transactTime") or o.get("updateTime") or o.get("time") or int(_time.time() * 1000)
        info = OrderHistoryInfo(order_id=str(o["orderId"]), account_id=self._ref.account_id, instrument_id=sym,
                                status=status, updated_at=_utc_ms(t), client_order_id=coid, label=label,
                                position_id=pos_id or (coid if intent is OrderIntent.OPEN else None),
                                direction=Direction.LONG, order_type=OrderType.MARKET,
                                requested_quantity=Decimal(o.get("origQty", "0")), executed_quantity=executed,
                                closing_order=intent is OrderIntent.CLOSE, created_at=_utc_ms(o.get("time", t)))
        prev = self._st.orders.get(coid)
        self._st.orders[coid] = info
        if prev is not None and prev.executed_quantity == executed and prev.status is status:
            return
        fills = o.get("fills") or []
        if executed > 0 and not fills and (prev is None or prev.executed_quantity < executed):
            try:
                trades = await self.rest.request("GET", "/api/v3/myTrades", {"symbol": sym, "orderId": o["orderId"]},
                                                 signed=True)
                fills = [{"price": x["price"], "qty": x["qty"], "commission": x["commission"],
                          "commissionAsset": x["commissionAsset"], "tradeId": x["id"]} for x in trades]
            except BinanceApiError:
                fills = []
        if executed <= 0:
            if status in (OrderHistoryStatus.REJECTED, OrderHistoryStatus.EXPIRED, OrderHistoryStatus.CANCELLED):
                kind = {OrderHistoryStatus.REJECTED: ExecutionEventKind.ORDER_REJECTED,
                        OrderHistoryStatus.EXPIRED: ExecutionEventKind.ORDER_EXPIRED}.get(status, ExecutionEventKind.ORDER_CANCELLED)
                await self._emit(ExecutionEvent(kind=kind, account_id=self._ref.account_id, occurred_at=info.updated_at,
                                                client_order_id=coid, order_id=info.order_id, order=info))
            return
        qty = sum((Decimal(f["qty"]) for f in fills), Decimal(0)) or executed
        avg = (sum((Decimal(f["price"]) * Decimal(f["qty"]) for f in fills), Decimal(0)) / qty) if fills else \
            Decimal(o.get("cummulativeQuoteQty", "0")) / executed
        base = sym[:-4] if sym.endswith("USDT") else sym
        fee_quote = Decimal(0)
        fee_base = Decimal(0)
        for f in fills:
            c = Decimal(f.get("commission", "0"))
            if f.get("commissionAsset") == "USDT":
                fee_quote += c
            elif f.get("commissionAsset") == base:
                fee_base += c
                fee_quote += c * Decimal(f["price"])
        deal_id = f"{info.order_id}-{len(fills)}-{executed}"
        if intent is OrderIntent.OPEN:
            pos = self._st.positions.get(coid)
            if pos is None:
                pos = _Pos(position_id=coid, symbol=sym, quantity=self._qty(sym, qty - fee_base) if sym in self._specs
                           else qty - fee_base, entry_price=avg, opened_at=info.updated_at, label=label)
                self._st.positions[coid] = pos
            deal = DealInfo(deal_id=deal_id, order_id=info.order_id, position_id=coid, account_id=self._ref.account_id,
                            instrument_id=sym, canonical_symbol=sym, direction=Direction.LONG, side=OrderSide.BUY,
                            is_closing=False, status=DealStatus.FILLED, quantity=qty, execution_price=avg,
                            executed_at=info.updated_at, commission=Money(fee_quote, "USDT") if fee_quote else None,
                            client_order_id=coid, label=label, pnl_basis=PnLBasis.UNKNOWN)
            pinfo = self._pinfo(pos)
        else:
            pos = self._st.positions.get(pos_id or "")
            entry = pos.entry_price if pos else avg
            gross = Money((avg - entry) * qty, "USDT")
            deal = DealInfo(deal_id=deal_id, order_id=info.order_id, position_id=pos_id, account_id=self._ref.account_id,
                            instrument_id=sym, canonical_symbol=sym, direction=Direction.LONG, side=OrderSide.SELL,
                            is_closing=True, status=DealStatus.FILLED, quantity=qty, execution_price=avg,
                            executed_at=info.updated_at, commission=Money(fee_quote, "USDT") if fee_quote else None,
                            broker_reported_pnl=gross, pnl_basis=PnLBasis.GROSS, client_order_id=coid,
                            label=pos.label if pos else label, is_stop_out=coid.endswith("-SL") if coid else False)
            if pos is not None:
                pos.quantity = max(Decimal(0), pos.quantity - qty)
                pinfo = self._pinfo(pos, closed=pos.quantity <= 0)
                if pos.quantity <= 0:
                    self._st.positions.pop(pos.position_id, None)
            else:
                pinfo = None
        if deal.deal_id in self._st.deals:
            return
        self._st.deals[deal.deal_id] = deal
        await self._emit(ExecutionEvent(
            kind=ExecutionEventKind.ORDER_FILLED if status is OrderHistoryStatus.FILLED else ExecutionEventKind.ORDER_PARTIALLY_FILLED,
            account_id=self._ref.account_id, occurred_at=info.updated_at, client_order_id=coid, order_id=info.order_id,
            position=pinfo, deal=deal, order=info, is_server_event=bool(coid and coid.endswith("-SL"))))
        if intent is OrderIntent.CLOSE and pinfo is not None and pinfo.status is PositionStatus.CLOSED:
            await self._emit(ExecutionEvent(kind=ExecutionEventKind.POSITION_CLOSED, account_id=self._ref.account_id,
                                            occurred_at=info.updated_at, position=pinfo))

    def _pinfo(self, p: _Pos, closed: bool = False) -> PositionInfo:
        return PositionInfo(position_id=p.position_id, account_id=self._ref.account_id, instrument_id=p.symbol,
                            canonical_symbol=p.symbol, direction=Direction.LONG, quantity=p.quantity,
                            entry_price=p.entry_price, opened_at=p.opened_at,
                            status=PositionStatus.CLOSED if closed else PositionStatus.OPEN,
                            client_order_id=p.position_id, label=p.label, stop_loss=p.stop_price,
                            broker_pnl_basis=PnLBasis.UNKNOWN)

    async def _poll_orders(self) -> None:
        for coid, (sym, _intent, _pos) in list(self._st.tracked.items()):
            info = self._st.orders.get(coid)
            if info is not None and info.status in (OrderHistoryStatus.FILLED, OrderHistoryStatus.CANCELLED,
                                                    OrderHistoryStatus.REJECTED, OrderHistoryStatus.EXPIRED):
                if not coid.endswith("-SL"):
                    continue
            try:
                o = await self.rest.request("GET", "/api/v3/order", {"symbol": sym, "origClientOrderId": coid}, signed=True)
            except BinanceApiError as exc:
                if exc.code == -2013:
                    continue
                return
            except httpx.HTTPError:
                return
            await self._apply_order(o)

    async def amend_protection(self, position_id: str, protection: ProtectionAmendment) -> OrderResult:
        now = datetime.now(timezone.utc)
        pos = self._st.positions.get(position_id)
        if pos is None:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="POSITION_NOT_FOUND", sent_to_broker=False)
        if pos.stop_order_id is not None:
            try:
                await self.rest.request("DELETE", "/api/v3/order", {"symbol": pos.symbol,
                                                                    "origClientOrderId": f"{position_id}-SL"}, signed=True)
            except BinanceApiError as exc:
                if exc.code != -2013:
                    return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                                       error_code=f"BINANCE_{exc.code}", error_message=exc.msg)
        tick = self._specs[pos.symbol].price_tick
        stop = protection.stop_loss.quantize(tick)
        coid = f"{position_id}-SL"[:36]
        self._st.tracked[coid] = (pos.symbol, OrderIntent.CLOSE, position_id)
        try:
            data = await self.rest.request("POST", "/api/v3/order", {
                "symbol": pos.symbol, "side": "SELL", "type": "STOP_LOSS", "quantity": str(self._qty(pos.symbol, pos.quantity)),
                "stopPrice": str(stop), "newClientOrderId": coid, "newOrderRespType": "RESULT"}, signed=True)
        except BinanceApiError as exc:
            return OrderResult(client_order_id=coid, outcome=OrderOutcome.UNKNOWN if exc.code == -1007 else OrderOutcome.REJECTED,
                               received_at=now, error_code=f"BINANCE_{exc.code}", error_message=exc.msg)
        pos.stop_order_id = str(data.get("orderId"))
        pos.stop_price = stop
        return OrderResult(client_order_id=coid, outcome=OrderOutcome.ACCEPTED, received_at=now, position_id=position_id,
                           stop_loss=stop, protection_confirmed=True, broker_order_id=pos.stop_order_id)

    async def amend_order(self, order_id, **kw) -> OrderResult:
        raise CapabilityUnavailableError("pending-order amendment is not used for spot MARKET entries")

    async def cancel_order(self, order_id: str) -> OrderResult:
        now = datetime.now(timezone.utc)
        info = next((o for o in self._st.orders.values() if o.order_id == order_id), None)
        if info is None:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="ORDER_NOT_FOUND", sent_to_broker=False)
        try:
            await self.rest.request("DELETE", "/api/v3/order", {"symbol": info.instrument_id, "orderId": order_id}, signed=True)
        except BinanceApiError as exc:
            return OrderResult(client_order_id=info.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=f"BINANCE_{exc.code}", error_message=exc.msg)
        return OrderResult(client_order_id=info.client_order_id, outcome=OrderOutcome.CANCELLED, received_at=now,
                           broker_order_id=order_id)

    async def close_position(self, position_id: str, quantity: Decimal, *, expected_position_quantity: Decimal,
                             local_ref: str) -> OrderResult:
        now = datetime.now(timezone.utc)
        pos = self._st.positions.get(position_id)
        if pos is None:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="POSITION_NOT_FOUND", sent_to_broker=False, position_id=position_id)
        if pos.quantity != expected_position_quantity:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=REJECT_POSITION_QUANTITY_CHANGED, sent_to_broker=False)
        if pos.stop_order_id is not None:  # free the locked quantity first
            try:
                await self.rest.request("DELETE", "/api/v3/order", {"symbol": pos.symbol,
                                                                    "origClientOrderId": f"{position_id}-SL"}, signed=True)
            except BinanceApiError as exc:
                if exc.code != -2013:
                    return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                                       error_code=f"BINANCE_{exc.code}", error_message=exc.msg)
            pos.stop_order_id = None
        coid = f"{position_id}-X"[:36]
        self._st.tracked[coid] = (pos.symbol, OrderIntent.CLOSE, position_id)
        try:
            data = await self.rest.request("POST", "/api/v3/order", {
                "symbol": pos.symbol, "side": "SELL", "type": "MARKET", "quantity": str(self._qty(pos.symbol, min(quantity, pos.quantity))),
                "newClientOrderId": coid, "newOrderRespType": "FULL"}, signed=True)
        except BinanceApiError as exc:
            if exc.code == -1007 or exc.status >= 500:
                return OrderResult(client_order_id=coid, outcome=OrderOutcome.UNKNOWN, received_at=now,
                                   error_code="TIMEOUT", position_id=position_id)
            return OrderResult(client_order_id=coid, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=f"BINANCE_{exc.code}", error_message=exc.msg, position_id=position_id)
        await self._apply_order(data)
        return OrderResult(client_order_id=coid, outcome=OrderOutcome.FILLED if data.get("status") == "FILLED"
                           else OrderOutcome.ACCEPTED, received_at=now, broker_order_id=str(data.get("orderId")),
                           position_id=position_id)

    # ---------------------------------------------------------------- state
    async def open_positions(self) -> Sequence[PositionInfo]:
        return [self._pinfo(p) for p in self._st.positions.values() if p.quantity > 0]

    async def pending_orders(self) -> Sequence[PendingOrderInfo]:
        out = []
        for sym in {s for s, _i, _p in self._st.tracked.values()}:
            for o in await self.rest.request("GET", "/api/v3/openOrders", {"symbol": sym}, signed=True):
                coid = o.get("clientOrderId")
                tr = self._st.tracked.get(coid)
                out.append(PendingOrderInfo(order_id=str(o["orderId"]), account_id=self._ref.account_id,
                                            instrument_id=sym, direction=Direction.LONG,
                                            intent=tr[1] if tr else OrderIntent.OPEN,
                                            order_type=OrderType.MARKET, quantity=Decimal(o["origQty"]),
                                            created_at=_utc_ms(o["time"]), client_order_id=coid,
                                            position_id=tr[2] if tr else None))
        return out

    async def deals(self, start: datetime, end: datetime) -> Sequence[DealInfo]:
        return [d for d in self._st.deals.values() if start <= d.executed_at < end]

    async def find_order(self, client_order_id: str, since: datetime) -> OrderHistoryInfo | None:
        sym = self._st.tracked.get(client_order_id, (None,))[0]
        if sym is None:
            return self._st.orders.get(client_order_id)
        try:
            o = await self.rest.request("GET", "/api/v3/order", {"symbol": sym, "origClientOrderId": client_order_id},
                                        signed=True)
        except BinanceApiError as exc:
            if exc.code == -2013:
                return None
            raise
        await self._apply_order(o)
        return self._st.orders.get(client_order_id)

    async def reconcile(self, history_since: datetime | None) -> ReconciliationSnapshot:
        """Query every tracked order by client id: a -2013 for an UNKNOWN entry
        is an absence proof only because the lookup is by exact id."""
        now = datetime.now(timezone.utc)
        complete = True
        for coid, (sym, _i, _p) in list(self._st.tracked.items()):
            try:
                o = await self.rest.request("GET", "/api/v3/order", {"symbol": sym, "origClientOrderId": coid}, signed=True)
                await self._apply_order(o)
            except BinanceApiError as exc:
                if exc.code != -2013:
                    complete = False
            except httpx.HTTPError:
                complete = False
        start = history_since or now - timedelta(days=1)
        return ReconciliationSnapshot(
            account_id=self._ref.account_id, taken_at=now, positions=tuple(await self.open_positions()),
            pending_orders=(), deals_since=tuple(d for d in self._st.deals.values() if d.executed_at >= start),
            deals_window_start=start, orders_since=tuple(self._st.orders.values()),
            orders_window_start=start - timedelta(days=3650), complete=complete)


class BinanceSpotAdapter(BrokerAdapter):
    provider = Provider.BINANCE

    def __init__(self, environment: BrokerEnvironment, api_key: Secret, api_secret: Secret, *,
                 transport: httpx.AsyncBaseTransport | None = None, base_url: str = TESTNET_REST) -> None:
        if environment is BrokerEnvironment.LIVE:
            raise LiveTradingDisabledError("Binance live trading is disabled in this build")
        assert_environment_permitted(environment)
        self.environment = environment
        self.rest = _Rest(base_url, api_key, api_secret, transport)
        self.handler: BrokerEventHandler | None = None
        self._accounts: dict[str, BinanceAccount] = {}

    @classmethod
    def from_vault(cls, vault, environment: BrokerEnvironment) -> "BinanceSpotAdapter":
        key = vault.get(Provider.BINANCE, environment, "api_key")
        sec = vault.get(Provider.BINANCE, environment, "api_secret")
        if key is None or sec is None:
            raise BrokerUnavailableError("Binance keys are missing; enter them in Settings")
        return cls(environment, key, sec)

    def availability(self) -> AdapterAvailability:
        return AdapterAvailability(provider=Provider.BINANCE, available=True, reason="Binance Spot Testnet")

    async def connect(self) -> None:
        t = await self.rest.request("GET", "/api/v3/time")
        self.rest.offset_ms = int(t["serverTime"]) - int(_time.time() * 1000)

    async def close(self) -> None:
        await self.rest.close()

    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self.handler = handler

    async def discover_accounts(self) -> Sequence[BrokerAccountRef]:
        acct = await self.rest.request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
        can_trade = bool(acct.get("canTrade", True))
        return [replace(BinanceAccount(self, "spot").account, can_trade=can_trade)]

    async def select_account(self, account_id: str) -> BinanceAccount:
        if account_id != "spot":
            raise BrokerEnvironmentError("Binance exposes a single spot account")
        if account_id not in self._accounts:
            self._accounts[account_id] = BinanceAccount(self, account_id)
        return self._accounts[account_id]


_ = asyncio
