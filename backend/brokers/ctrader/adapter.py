"""cTrader Open API adapter - DEMO only (WP-E; spec section 5).

Bring-up: TLS TCP -> ApplicationAuth -> GetAccountListByAccessToken (live
accounts listed as not selectable) -> explicit ``select_account`` ->
AccountAuth -> Trader -> assets/symbols -> Reconcile -> SubscribeSpots.

Units (research 6): volume /100, integer prices /100000, money by the same
message's ``moneyDigits``, doubles via ``decimal_from_wire_double``.
Protection: MARKET entries carry ``relativeStopLoss/relativeTakeProfit``
(the sized distance rounded UP to the tick); the engine verifies the actual
stop on the fill and amends immediately if missing.
Exits: ``ClosePositionReq{positionId, volume}`` only - never an opposite order.
Re-authorisation happens in place (same handles; no new workers - T21).
Items marked UNVERIFIED in the research stay conservative here (commission
sign, point size, step origin BOTH, GROSS P&L basis).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from backend.brokers.base import (
    AccountSnapshot,
    AdapterAvailability,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerAdapter,
    BrokerCapabilities,
    BrokerEventHandler,
    CommissionRule,
    ConnectionEvent,
    DealInfo,
    ExecutionEvent,
    FinancingRule,
    HolidaySpec,
    InstrumentSpec,
    MarginRule,
    OrderHistoryInfo,
    OrderRequest,
    OrderResult,
    PendingOrderInfo,
    PositionInfo,
    ProtectionAmendment,
    ProtectionCapabilities,
    Quote,
    QuoteEvent,
    REJECT_ACCOUNT_REAUTHORISING,
    REJECT_POSITION_QUANTITY_CHANGED,
    ReconciliationSnapshot,
    StopDistanceRule,
    TradingScheduleSpec,
    WeeklyInterval,
)
from backend.brokers.ctrader import codec
from backend.brokers.ctrader.config import DEMO_HOST, PROTOBUF_PORT, host_for
from backend.brokers.ctrader.proto import OpenApiMessages_pb2 as M
from backend.brokers.ctrader.proto import OpenApiModelMessages_pb2 as Mo
from backend.brokers.ctrader.transport import CTraderError, Transport, payload_type
from backend.calendars.timezones import to_iana
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    CommissionType,
    ConnectionEventKind,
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
from backend.core.errors import BrokerEnvironmentError, CapabilityUnavailableError, LiveTradingDisabledError
from backend.core.money import Money, decimal_from_wire_double, decimal_to_wire_double

__all__ = ["CTraderAdapter", "CTraderAccount", "CANONICAL_FX"]

CANONICAL_FX = ("EURUSD", "GBPUSD", "USDJPY", "USDZAR", "EURGBP")
_E = Mo.ProtoOAExecutionType
_EXEC_KIND = {
    _E.Value("ORDER_ACCEPTED"): ExecutionEventKind.ORDER_ACCEPTED, _E.Value("ORDER_FILLED"): ExecutionEventKind.ORDER_FILLED,
    _E.Value("ORDER_PARTIAL_FILL"): ExecutionEventKind.ORDER_PARTIALLY_FILLED,
    _E.Value("ORDER_REPLACED"): ExecutionEventKind.PROTECTION_CHANGED,
    _E.Value("ORDER_CANCELLED"): ExecutionEventKind.ORDER_CANCELLED, _E.Value("ORDER_EXPIRED"): ExecutionEventKind.ORDER_EXPIRED,
    _E.Value("ORDER_REJECTED"): ExecutionEventKind.ORDER_REJECTED,
    _E.Value("ORDER_CANCEL_REJECTED"): ExecutionEventKind.ORDER_CANCEL_REJECTED,
    _E.Value("SWAP"): ExecutionEventKind.FINANCING_CHARGED, _E.Value("DEPOSIT_WITHDRAW"): ExecutionEventKind.BALANCE_CHANGE,
    _E.Value("BONUS_DEPOSIT_WITHDRAW"): ExecutionEventKind.BALANCE_CHANGE,
}
_DEAL_STATUS = {2: DealStatus.FILLED, 3: DealStatus.PARTIALLY_FILLED, 4: DealStatus.REJECTED, 5: DealStatus.REJECTED,
                6: DealStatus.ERROR, 7: DealStatus.ERROR}
_ORDER_STATUS = {1: OrderHistoryStatus.ACCEPTED, 2: OrderHistoryStatus.FILLED, 3: OrderHistoryStatus.REJECTED,
                 4: OrderHistoryStatus.EXPIRED, 5: OrderHistoryStatus.CANCELLED}
_ORDER_TYPE = {1: OrderType.MARKET, 2: OrderType.LIMIT, 3: OrderType.STOP, 5: OrderType.MARKET_RANGE, 6: OrderType.STOP_LIMIT}
_COMMISSION = {1: CommissionType.PER_MILLION_NOTIONAL, 2: CommissionType.PER_LOT, 3: CommissionType.PERCENTAGE_OF_VALUE,
               4: CommissionType.QUOTE_CCY_PER_LOT}


def _ms(ts: int) -> datetime:
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)


def _side_dir(trade_side: int) -> Direction:
    return Direction.LONG if trade_side == 1 else Direction.SHORT


def _charge(m: Money | None) -> Money | None:
    """Normalise a broker cost to a positive charge (cTrader reports costs as
    negative values - sign UNVERIFIED; costs are never treated as credits)."""
    if m is None or m.amount == 0:
        return None
    return Money(abs(m.amount), m.currency)


class CTraderAccount(BrokerAccountSession):
    def __init__(self, adapter: "CTraderAdapter", ref: BrokerAccountRef, ctid: int) -> None:
        self._ad = adapter
        self._ref = ref
        self.ctid = ctid
        self.authorised = False
        self.trader = None
        self.currency = ref.currency or "USD"
        self.money_digits: int | None = None
        self._assets: dict[int, str] = {}
        self._symbols_by_name: dict[str, int] = {}
        self._light: dict[int, object] = {}
        self._specs: dict[str, InstrumentSpec] = {}  # broker id -> spec
        self._digits: dict[str, int] = {}
        self._quotes: dict[str, Quote] = {}
        self._half: dict[str, tuple[Decimal | None, Decimal | None]] = {}
        self._positions: dict[str, PositionInfo] = {}
        self._subscribed: set[int] = set()

    @property
    def account(self) -> BrokerAccountRef:
        return self._ref

    # --------------------------------------------------------------- auth
    async def authorise(self) -> None:
        token = await self._ad.oauth.access_token()
        await self._ad.t.request(M.ProtoOAAccountAuthReq(ctidTraderAccountId=self.ctid, accessToken=token.reveal()),
                                 expect=(M.ProtoOAAccountAuthRes,))
        res = await self._ad.t.request(M.ProtoOATraderReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOATraderRes,))
        self.trader = res.trader
        self.money_digits = res.trader.moneyDigits if res.trader.HasField("moneyDigits") else None
        assets = await self._ad.t.request(M.ProtoOAAssetListReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOAAssetListRes,))
        self._assets = {a.assetId: a.name for a in assets.asset}
        self.currency = self._assets.get(res.trader.depositAssetId, self.currency)
        self.authorised = True
        if self._subscribed:
            with contextlib.suppress(CTraderError):
                await self._ad.t.request(M.ProtoOASubscribeSpotsReq(ctidTraderAccountId=self.ctid,
                                                                     symbolId=sorted(self._subscribed)),
                                         expect=(M.ProtoOASubscribeSpotsRes,))

    def _require(self) -> OrderResult | None:
        if not self.authorised:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=datetime.now(timezone.utc),
                               error_code=REJECT_ACCOUNT_REAUTHORISING, sent_to_broker=False)
        return None

    # ------------------------------------------------------------- metadata
    async def capabilities(self) -> BrokerCapabilities:
        tr = self.trader
        acct_type = tr.accountType if tr is not None else 0
        mode = {0: AccountPositionMode.HEDGING, 1: AccountPositionMode.NETTING}.get(acct_type, AccountPositionMode.SPREAD_BETTING)
        full = tr is not None and tr.accessRights == 0 and self._ref.can_trade
        lev = Decimal(tr.leverageInCents) / 100 if tr is not None and tr.HasField("leverageInCents") else None
        return BrokerCapabilities(
            provider=Provider.CTRADER, environment=BrokerEnvironment.DEMO, account_id=self._ref.account_id,
            supported_markets=frozenset({MarketType.FOREX}),
            supported_order_types=frozenset({OrderType.MARKET}), long_supported=True, short_supported=True,
            position_mode=mode, position_specific_close=True,
            protection=ProtectionCapabilities(attached_stop_loss_on_market=True, attached_take_profit_on_market=True,
                                              relative_protection_only_on_market=True, amend_position_protection=True,
                                              guaranteed_stop_required=bool(tr is not None and tr.isLimitedRisk)),
            trading_permitted=full, expected_margin_query=True, broker_pnl_basis=PnLBasis.GROSS,
            account_currency=self.currency, offered_leverage=lev, discovered_at=datetime.now(timezone.utc),
            notes=("UNVERIFIED items per docs/research/ctrader-open-api.md section 12",))

    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        if not self._symbols_by_name:
            light = await self._ad.t.request(M.ProtoOASymbolsListReq(ctidTraderAccountId=self.ctid),
                                             expect=(M.ProtoOASymbolsListRes,))
            self._light = {s.symbolId: s for s in light.symbol}
            self._symbols_by_name = {s.symbolName.replace("/", "").upper(): s.symbolId for s in light.symbol if s.enabled}
        wanted = {c: self._symbols_by_name[c] for c in canonical_symbols if c in self._symbols_by_name}
        missing = [sid for sid in wanted.values() if str(sid) not in self._specs]
        if missing:
            full = await self._ad.t.request(M.ProtoOASymbolByIdReq(ctidTraderAccountId=self.ctid, symbolId=missing),
                                            expect=(M.ProtoOASymbolByIdRes,))
            names = {v: k for k, v in self._symbols_by_name.items()}
            for s in full.symbol:
                spec = self._spec_from(s, names.get(s.symbolId, str(s.symbolId)))
                if spec is not None:
                    self._specs[spec.broker_instrument_id] = spec
                    self._digits[spec.broker_instrument_id] = spec.price_digits
        return {c: self._specs[str(sid)] for c, sid in wanted.items() if str(sid) in self._specs}

    def _spec_from(self, s, name: str) -> InstrumentSpec | None:
        light = self._light.get(s.symbolId)
        base = self._assets.get(light.baseAssetId, name[:3]) if light else name[:3]
        quote = self._assets.get(light.quoteAssetId, name[3:]) if light else name[3:]
        tz = to_iana(s.scheduleTimeZone) or s.scheduleTimeZone or "UTC"
        intervals = tuple(WeeklyInterval(start_second=i.startSecond, end_second=i.endSecond) for i in s.schedule
                          if 0 <= i.startSecond < i.endSecond <= 7 * 86400)
        holidays = tuple(HolidaySpec(name=h.name, holiday_date=date(1970, 1, 1) + timedelta(days=h.holidayDate),
                                     recurring_yearly=h.isRecurring, timezone=h.scheduleTimeZone or tz,
                                     start_second=h.startSecond if h.HasField("startSecond") else None,
                                     end_second=h.endSecond if h.HasField("endSecond") else None) for h in s.holiday)
        digits = s.digits
        tick = Decimal(1).scaleb(-digits)
        pip = Decimal(1).scaleb(-s.pipPosition)
        ctype = _COMMISSION.get(s.commissionType, CommissionType.UNKNOWN)
        rate = Decimal(s.preciseTradingCommissionRate)
        rate = rate.scaleb(-7) if ctype is CommissionType.PERCENTAGE_OF_VALUE else rate.scaleb(-8)  # %x10^5 -> fraction
        min_ccy = quote if s.minCommissionType == 2 else (s.minCommissionAsset or "USD")
        minimum = Money(Decimal(s.preciseMinCommission).scaleb(-8), min_ccy) if s.preciseMinCommission else None
        swap_type = {0: FinancingType.PIPS, 1: FinancingType.ANNUAL_PERCENTAGE, 2: FinancingType.POINTS}.get(
            s.swapCalculationType, FinancingType.UNKNOWN)
        triple = (s.swapRollover3Days - 1) if 1 <= s.swapRollover3Days <= 7 else None
        lev = Decimal(self.trader.leverageInCents) / 100 if self.trader is not None and self.trader.leverageInCents else None
        sl_points = Decimal(s.slDistance) if s.HasField("slDistance") else Decimal(0)
        # UNVERIFIED point size: be conservative - at least the points as ticks and at least one pip.
        conservative = max(sl_points * tick, pip) if s.distanceSetIn != 2 else None
        try:
            return InstrumentSpec(
                provider=Provider.CTRADER, environment=BrokerEnvironment.DEMO, account_id=self._ref.account_id,
                broker_instrument_id=str(s.symbolId), broker_symbol=name, canonical_symbol=name,
                market_type=MarketType.FOREX, base_currency=base, quote_currency=quote, price_digits=digits,
                pip_size=pip, contract_size=codec.units_from_volume(s.lotSize) if s.lotSize else Decimal(100_000),
                min_quantity=codec.units_from_volume(s.minVolume), max_quantity=codec.units_from_volume(s.maxVolume) if s.maxVolume else None,
                quantity_step=codec.units_from_volume(s.stepVolume), step_origin=VolumeStepOrigin.BOTH,
                trading_availability=TradingAvailability.ENABLED if s.tradingMode == 0 else (
                    TradingAvailability.CLOSE_ONLY if s.tradingMode in (1, 3) else TradingAvailability.DISABLED),
                short_selling_allowed=s.enableShortSelling if s.HasField("enableShortSelling") else True,
                schedule=TradingScheduleSpec(timezone=tz, weekly_intervals=intervals, holidays=holidays),
                commission=CommissionRule(commission_type=ctype, rate=rate, rate_currency="USD" if ctype in (
                    CommissionType.PER_MILLION_NOTIONAL, CommissionType.PER_LOT) else quote, minimum=minimum),
                financing=FinancingRule(financing_type=swap_type,
                                        long_rate=decimal_from_wire_double(float(s.swapLong)) if s.HasField("swapLong") else Decimal(0),
                                        short_rate=decimal_from_wire_double(float(s.swapShort)) if s.HasField("swapShort") else Decimal(0),
                                        triple_charge_weekday=triple,
                                        rollover_time_utc_minutes=s.swapTime if s.HasField("swapTime") else None),
                margin=MarginRule(initial_margin_rate=(Decimal(1) / lev) if lev else None, margin_currency=base),
                stop_distance=StopDistanceRule(min_stop_loss_distance=sl_points,
                                               min_take_profit_distance=Decimal(s.tpDistance) if s.HasField("tpDistance") else Decimal(0),
                                               unit=StopDistanceUnit.POINTS if s.distanceSetIn != 2 else StopDistanceUnit.PERCENTAGE,
                                               verified=False, conservative_min_distance=conservative),
                pnl_conversion_fee_rate=Decimal(s.pnlConversionFeeRate).scaleb(-4) if s.pnlConversionFeeRate else Decimal(0),
                as_of=datetime.now(timezone.utc))
        except ValueError:
            return None

    # --------------------------------------------------------------- quotes
    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        new = [int(i) for i in instrument_ids if int(i) not in self._subscribed]
        if not new:
            return
        self._subscribed.update(new)
        with contextlib.suppress(CTraderError):
            await self._ad.t.request(M.ProtoOASubscribeSpotsReq(ctidTraderAccountId=self.ctid, symbolId=new),
                                     expect=(M.ProtoOASubscribeSpotsRes,))

    async def unsubscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        ids = [int(i) for i in instrument_ids if int(i) in self._subscribed]
        self._subscribed.difference_update(ids)
        if ids:
            with contextlib.suppress(CTraderError):
                await self._ad.t.request(M.ProtoOAUnsubscribeSpotsReq(ctidTraderAccountId=self.ctid, symbolId=ids),
                                         expect=(M.ProtoOAUnsubscribeSpotsRes,))

    def last_quote(self, instrument_id: str) -> Quote | None:
        return self._quotes.get(instrument_id)

    def on_spot(self, ev) -> Quote | None:
        iid = str(ev.symbolId)
        digits = self._digits.get(iid, 5)
        bid, ask = self._half.get(iid, (None, None))
        if ev.HasField("bid"):
            bid = codec.price_from_int(ev.bid, digits)
        if ev.HasField("ask"):
            ask = codec.price_from_int(ev.ask, digits)
        self._half[iid] = (bid, ask)
        if bid is None or ask is None or bid <= 0 or ask < bid:
            return None
        now = datetime.now(timezone.utc)
        ts = _ms(ev.timestamp) if ev.HasField("timestamp") and ev.timestamp else now
        q = Quote(instrument_id=iid, bid=bid, ask=ask, time=min(ts, now), received_at=now)
        self._quotes[iid] = q
        return q

    # ---------------------------------------------------------------- state
    def _cur(self, raw: int, digits: int | None) -> Money:
        return codec.money_from_raw(raw, digits, self.currency)

    def _pos(self, p) -> PositionInfo:
        td = p.tradeData
        md = p.moneyDigits if p.HasField("moneyDigits") else self.money_digits
        digits = self._digits.get(str(td.symbolId), 5)
        info = PositionInfo(
            position_id=str(p.positionId), account_id=self._ref.account_id, instrument_id=str(td.symbolId),
            canonical_symbol=self._name(td.symbolId), direction=_side_dir(td.tradeSide),
            quantity=codec.units_from_volume(td.volume), entry_price=decimal_from_wire_double(p.price, digits) if p.HasField("price") else Decimal(0),
            opened_at=_ms(td.openTimestamp), status=PositionStatus.CLOSED if p.positionStatus == 2 else PositionStatus.OPEN,
            label=td.label or None, stop_loss=decimal_from_wire_double(p.stopLoss, digits) if p.HasField("stopLoss") else None,
            take_profit=decimal_from_wire_double(p.takeProfit, digits) if p.HasField("takeProfit") else None,
            guaranteed_stop=p.guaranteedStopLoss,
            accrued_financing=(Money(-self._cur(p.swap, md).amount, self.currency) if p.HasField("swap") and md is not None else None),
            accrued_commission=_charge(self._cur(p.commission, md)) if p.HasField("commission") and md is not None else None,
            used_margin=self._cur(p.usedMargin, md) if p.HasField("usedMargin") and md is not None else None,
            broker_pnl_basis=PnLBasis.GROSS)
        if info.status is PositionStatus.OPEN:
            self._positions[info.position_id] = info
        else:
            self._positions.pop(info.position_id, None)
        return info

    def _name(self, symbol_id: int) -> str:
        spec = self._specs.get(str(symbol_id))
        return spec.canonical_symbol if spec else str(symbol_id)

    def _deal(self, d) -> DealInfo:
        md = d.moneyDigits if d.HasField("moneyDigits") else self.money_digits
        digits = self._digits.get(str(d.symbolId), 5)
        side = OrderSide.BUY if d.tradeSide == 1 else OrderSide.SELL
        closing = d.HasField("closePositionDetail")
        direction = (Direction.SHORT if side is OrderSide.BUY else Direction.LONG) if closing else _side_dir(d.tradeSide)
        cpd = d.closePositionDetail if closing else None
        cmd = (cpd.moneyDigits if cpd is not None and cpd.HasField("moneyDigits") else md)
        gross = self._cur(cpd.grossProfit, cmd) if cpd is not None and cmd is not None else None
        status = _DEAL_STATUS.get(d.dealStatus, DealStatus.ERROR)
        qty = codec.units_from_volume(d.filledVolume) if d.HasField("filledVolume") else codec.units_from_volume(d.volume)
        return DealInfo(
            deal_id=str(d.dealId), order_id=str(d.orderId), position_id=str(d.positionId), account_id=self._ref.account_id,
            instrument_id=str(d.symbolId), canonical_symbol=self._name(d.symbolId), direction=direction, side=side,
            is_closing=closing, status=status if (status is not DealStatus.FILLED or qty > 0) else DealStatus.ERROR,
            quantity=qty,
            execution_price=decimal_from_wire_double(d.executionPrice, digits) if d.HasField("executionPrice") else Decimal(0),
            executed_at=_ms(d.executionTimestamp or d.createTimestamp), requested_quantity=codec.units_from_volume(d.volume),
            commission=_charge(self._cur(d.commission, md)) if d.HasField("commission") and md is not None else None,
            closed_portion_commission=_charge(self._cur(cpd.commission, cmd)) if cpd is not None and cmd is not None else None,
            closed_portion_financing=(Money(-self._cur(cpd.swap, cmd).amount, self.currency) if cpd is not None and cmd is not None else None),
            broker_reported_pnl=gross, pnl_basis=PnLBasis.GROSS if gross is not None else PnLBasis.UNKNOWN,
            balance_after=self._cur(cpd.balance, cmd) if cpd is not None and cmd is not None and cpd.HasField("balance") else None,
            balance_version=cpd.balanceVersion if cpd is not None and cpd.HasField("balanceVersion") else None,
            label=d.label or None,
            quote_to_account_rate=decimal_from_wire_double(cpd.quoteToDepositConversionRate) if cpd is not None and cpd.HasField("quoteToDepositConversionRate") else None)

    def _order(self, o) -> OrderHistoryInfo:
        td = o.tradeData
        return OrderHistoryInfo(
            order_id=str(o.orderId), account_id=self._ref.account_id, instrument_id=str(td.symbolId),
            status=_ORDER_STATUS.get(o.orderStatus, OrderHistoryStatus.UNKNOWN), updated_at=_ms(o.utcLastUpdateTimestamp or td.openTimestamp),
            client_order_id=o.clientOrderId or None, label=td.label or None,
            position_id=str(o.positionId) if o.HasField("positionId") else None, direction=_side_dir(td.tradeSide),
            order_type=_ORDER_TYPE.get(o.orderType), requested_quantity=codec.units_from_volume(td.volume),
            executed_quantity=codec.units_from_volume(o.executedVolume) if o.HasField("executedVolume") else Decimal(0),
            closing_order=o.closingOrder, is_stop_out=o.isStopOut, created_at=_ms(td.openTimestamp) if td.openTimestamp else None)

    async def on_execution(self, ev) -> ExecutionEvent:
        kind = _EXEC_KIND.get(ev.executionType, ExecutionEventKind.OTHER)
        pos = self._pos(ev.position) if ev.HasField("position") else None
        deal = self._deal(ev.deal) if ev.HasField("deal") else None
        order = self._order(ev.order) if ev.HasField("order") else None
        if pos is not None and order is not None and order.client_order_id and pos.client_order_id is None:
            pos = replace(pos, client_order_id=order.client_order_id)
            self._positions[pos.position_id] = pos if pos.status is PositionStatus.OPEN else self._positions.get(pos.position_id, pos)
        if deal is not None and order is not None and order.client_order_id:
            deal = replace(deal, client_order_id=order.client_order_id, is_stop_out=order.is_stop_out)
        return ExecutionEvent(kind=kind, account_id=self._ref.account_id, occurred_at=datetime.now(timezone.utc),
                              client_order_id=order.client_order_id if order else None,
                              order_id=order.order_id if order else None, position=pos, deal=deal, order=order,
                              is_server_event=ev.isServerEvent, error_code=ev.errorCode or None,
                              raw_type=Mo.ProtoOAExecutionType.Name(ev.executionType))

    async def account_snapshot(self) -> AccountSnapshot:
        res = await self._ad.t.request(M.ProtoOATraderReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOATraderRes,))
        self.trader = res.trader
        md = res.trader.moneyDigits if res.trader.HasField("moneyDigits") else None
        bal = self._cur(res.trader.balance, md)
        used = Money.zero(self.currency)
        for p in self._positions.values():
            if p.used_margin is not None:
                used = used + p.used_margin
        equity = None
        try:
            pnl = await self._ad.t.request(M.ProtoOAGetPositionUnrealizedPnLReq(ctidTraderAccountId=self.ctid),
                                           expect=(M.ProtoOAGetPositionUnrealizedPnLRes,))
            equity = bal + self._cur(sum(x.netUnrealizedPnL for x in pnl.positionUnrealizedPnL), pnl.moneyDigits)
        except (CTraderError, asyncio.TimeoutError):
            equity = None
        src = FigureSource.DERIVED_BROKER_PNL if equity is not None else FigureSource.UNAVAILABLE
        return AccountSnapshot(provider=Provider.CTRADER, environment=BrokerEnvironment.DEMO,
                               account_id=self._ref.account_id, currency=self.currency, cash_balance=bal, equity=equity,
                               margin_used=used if equity is not None else None,
                               free_margin=(equity - used) if equity is not None else None, as_of=datetime.now(timezone.utc),
                               equity_source=src, margin_used_source=src, free_margin_source=src,
                               balance_version=res.trader.balanceVersion,
                               offered_leverage=Decimal(res.trader.leverageInCents) / 100 if res.trader.leverageInCents else None)

    async def expected_margin(self, instrument_id: str, direction: Direction, quantities: Sequence[Decimal]) -> dict[Decimal, Money]:
        res = await self._ad.t.request(M.ProtoOAExpectedMarginReq(ctidTraderAccountId=self.ctid, symbolId=int(instrument_id),
                                                                   volume=[codec.volume_from_units(q) for q in quantities]),
                                       expect=(M.ProtoOAExpectedMarginRes,))
        out = {}
        for m in res.margin:
            raw = m.buyMargin if direction is Direction.LONG else m.sellMargin
            out[codec.units_from_volume(m.volume)] = self._cur(raw, res.moneyDigits)
        return out

    # -------------------------------------------------------------- trading
    async def place_order(self, request: OrderRequest) -> OrderResult:
        now = datetime.now(timezone.utc)
        if (r := self._require()) is not None:
            return replace(r, client_order_id=request.client_order_id)
        if request.intent is not OrderIntent.OPEN or request.order_type is not OrderType.MARKET:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="ORDER_TYPE_UNSUPPORTED", sent_to_broker=False)
        if request.max_slippage is not None:
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code="SLIPPAGE_LIMIT_UNSUPPORTED", sent_to_broker=False)
        digits = self._digits.get(request.instrument_id, 5)
        req = M.ProtoOANewOrderReq(ctidTraderAccountId=self.ctid, symbolId=int(request.instrument_id), orderType=1,
                                   tradeSide=1 if request.direction is Direction.LONG else 2,
                                   volume=codec.volume_from_units(request.quantity), clientOrderId=request.client_order_id,
                                   label=(request.label or "")[:100])
        p = request.protection
        if p is not None and p.stop_loss_distance is not None:
            req.relativeStopLoss = codec.relative_from_distance(p.stop_loss_distance, digits)
        if p is not None and p.take_profit_distance is not None:
            req.relativeTakeProfit = codec.relative_from_distance(p.take_profit_distance, digits)
        if p is not None and p.guaranteed:
            req.guaranteedStopLoss = True
        try:
            ev = await self._ad.t.request(req, expect=(M.ProtoOAExecutionEvent,))
        except CTraderError as exc:
            if exc.code in ("TIMEOUT_ERROR",):
                return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.UNKNOWN, received_at=now,
                                   error_code=exc.code)
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=exc.code, error_message=exc.description, retry_after_seconds=exc.retry_after)
        except (asyncio.TimeoutError, ConnectionError):
            return OrderResult(client_order_id=request.client_order_id, outcome=OrderOutcome.UNKNOWN, received_at=now,
                               error_code="NO_RESPONSE")
        x = await self.on_execution(ev)
        outcome = {ExecutionEventKind.ORDER_FILLED: OrderOutcome.FILLED, ExecutionEventKind.ORDER_ACCEPTED: OrderOutcome.ACCEPTED,
                   ExecutionEventKind.ORDER_PARTIALLY_FILLED: OrderOutcome.PARTIALLY_FILLED,
                   ExecutionEventKind.ORDER_REJECTED: OrderOutcome.REJECTED}.get(x.kind, OrderOutcome.ACCEPTED)
        return OrderResult(client_order_id=request.client_order_id, outcome=outcome, received_at=now,
                           broker_order_id=x.order_id, position_id=x.position.position_id if x.position else None,
                           filled_quantity=x.deal.quantity if x.deal else Decimal(0),
                           average_fill_price=x.deal.execution_price if x.deal else None,
                           stop_loss=x.position.stop_loss if x.position else None,
                           take_profit=x.position.take_profit if x.position else None,
                           protection_confirmed=(x.position.stop_loss is not None) if x.position else None)

    async def amend_protection(self, position_id: str, protection: ProtectionAmendment) -> OrderResult:
        now = datetime.now(timezone.utc)
        if (r := self._require()) is not None:
            return r
        pos = self._positions.get(position_id)
        digits = self._digits.get(pos.instrument_id, 5) if pos else 5
        req = M.ProtoOAAmendPositionSLTPReq(ctidTraderAccountId=self.ctid, positionId=int(position_id),
                                            stopLoss=decimal_to_wire_double(protection.stop_loss, digits))
        tp = protection.take_profit if protection.take_profit is not None else (
            None if protection.clear_take_profit else (pos.take_profit if pos else None))
        if tp is not None:
            req.takeProfit = decimal_to_wire_double(tp, digits)  # always re-send (omission may clear - UNVERIFIED)
        if protection.guaranteed:
            req.guaranteedStopLoss = True
        try:
            ev = await self._ad.t.request(req, expect=(M.ProtoOAExecutionEvent,))
        except CTraderError as exc:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now, error_code=exc.code,
                               error_message=exc.description, position_id=position_id)
        except (asyncio.TimeoutError, ConnectionError):
            return OrderResult(client_order_id=None, outcome=OrderOutcome.UNKNOWN, received_at=now, error_code="NO_RESPONSE",
                               position_id=position_id)
        x = await self.on_execution(ev)
        return OrderResult(client_order_id=None, outcome=OrderOutcome.ACCEPTED, received_at=now, position_id=position_id,
                           stop_loss=x.position.stop_loss if x.position else None,
                           take_profit=x.position.take_profit if x.position else None,
                           protection_confirmed=bool(x.position and x.position.stop_loss is not None))

    async def amend_order(self, order_id, **kw) -> OrderResult:
        raise CapabilityUnavailableError("pending orders are not used by this build")

    async def cancel_order(self, order_id: str) -> OrderResult:
        now = datetime.now(timezone.utc)
        if (r := self._require()) is not None:
            return r
        try:
            ev = await self._ad.t.request(M.ProtoOACancelOrderReq(ctidTraderAccountId=self.ctid, orderId=int(order_id)),
                                          expect=(M.ProtoOAExecutionEvent,))
        except CTraderError as exc:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now, error_code=exc.code)
        except (asyncio.TimeoutError, ConnectionError):
            return OrderResult(client_order_id=None, outcome=OrderOutcome.UNKNOWN, received_at=now, error_code="NO_RESPONSE")
        await self.on_execution(ev)
        return OrderResult(client_order_id=None, outcome=OrderOutcome.CANCELLED, received_at=now, broker_order_id=order_id)

    async def close_position(self, position_id: str, quantity: Decimal, *, expected_position_quantity: Decimal,
                             local_ref: str) -> OrderResult:
        now = datetime.now(timezone.utc)
        if (r := self._require()) is not None:
            return r
        pos = self._positions.get(position_id)
        if pos is None or pos.quantity != expected_position_quantity:
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now,
                               error_code=REJECT_POSITION_QUANTITY_CHANGED, sent_to_broker=False, position_id=position_id)
        try:
            ev = await self._ad.t.request(M.ProtoOAClosePositionReq(ctidTraderAccountId=self.ctid, positionId=int(position_id),
                                                                    volume=codec.volume_from_units(min(quantity, pos.quantity))),
                                          expect=(M.ProtoOAExecutionEvent,))
        except CTraderError as exc:
            if exc.code == "TIMEOUT_ERROR":
                return OrderResult(client_order_id=None, outcome=OrderOutcome.UNKNOWN, received_at=now, error_code=exc.code,
                                   position_id=position_id)
            return OrderResult(client_order_id=None, outcome=OrderOutcome.REJECTED, received_at=now, error_code=exc.code,
                               error_message=exc.description, position_id=position_id)
        except (asyncio.TimeoutError, ConnectionError):
            return OrderResult(client_order_id=None, outcome=OrderOutcome.UNKNOWN, received_at=now, error_code="NO_RESPONSE",
                               position_id=position_id)
        x = await self.on_execution(ev)
        return OrderResult(client_order_id=None, outcome=OrderOutcome.FILLED if x.kind is ExecutionEventKind.ORDER_FILLED
                           else OrderOutcome.ACCEPTED, received_at=now, broker_order_id=x.order_id, position_id=position_id)

    # ----------------------------------------------------------- history
    async def open_positions(self) -> Sequence[PositionInfo]:
        res = await self._ad.t.request(M.ProtoOAReconcileReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOAReconcileRes,))
        return [self._pos(p) for p in res.position]

    async def pending_orders(self) -> Sequence[PendingOrderInfo]:
        res = await self._ad.t.request(M.ProtoOAReconcileReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOAReconcileRes,))
        out = []
        for o in res.order:
            info = self._order(o)
            out.append(PendingOrderInfo(order_id=info.order_id, account_id=self._ref.account_id, instrument_id=info.instrument_id,
                                        direction=info.direction or Direction.LONG,
                                        intent=OrderIntent.CLOSE if info.closing_order else OrderIntent.OPEN,
                                        order_type=info.order_type or OrderType.MARKET,
                                        quantity=info.requested_quantity or Decimal(0), created_at=info.created_at or info.updated_at,
                                        client_order_id=info.client_order_id, label=info.label, position_id=info.position_id))
        return out

    async def _paged(self, req_cls, res_cls, field: str, start: datetime, end: datetime) -> tuple[list, bool]:
        out: list = []
        window = timedelta(days=1)
        t = start
        complete = True
        while t < end:
            t2 = min(t + window, end)
            res = await self._ad.t.request(req_cls(ctidTraderAccountId=self.ctid, fromTimestamp=int(t.timestamp() * 1000),
                                                   toTimestamp=int(t2.timestamp() * 1000)), expect=(res_cls,))
            if res.hasMore and window > timedelta(minutes=1):
                window = window / 4  # narrow the window: there is no cursor
                continue
            if res.hasMore:
                complete = False
            out.extend(getattr(res, field))
            t = t2
            window = timedelta(days=1)
        return out, complete

    async def deals(self, start: datetime, end: datetime) -> Sequence[DealInfo]:
        raw, complete = await self._paged(M.ProtoOADealListReq, M.ProtoOADealListRes, "deal", start, end)
        if not complete:
            raise RuntimeError("deal history incomplete")
        return [self._deal(d) for d in raw]

    async def find_order(self, client_order_id: str, since: datetime) -> OrderHistoryInfo | None:
        raw, complete = await self._paged(M.ProtoOAOrderListReq, M.ProtoOAOrderListRes, "order", since,
                                          datetime.now(timezone.utc) + timedelta(seconds=1))
        if not complete:
            raise RuntimeError("order history incomplete")
        for o in raw:
            if o.clientOrderId == client_order_id:
                return self._order(o)
        return None

    async def reconcile(self, history_since: datetime | None) -> ReconciliationSnapshot:
        now = datetime.now(timezone.utc)
        start = history_since or now - timedelta(days=1)
        rec = await self._ad.t.request(M.ProtoOAReconcileReq(ctidTraderAccountId=self.ctid), expect=(M.ProtoOAReconcileRes,))
        orders_raw, oc = await self._paged(M.ProtoOAOrderListReq, M.ProtoOAOrderListRes, "order", start, now + timedelta(seconds=1))
        deals_raw, dc = await self._paged(M.ProtoOADealListReq, M.ProtoOADealListRes, "deal", start, now + timedelta(seconds=1))
        orders = [self._order(o) for o in orders_raw]
        by_pos = {o.position_id: o.client_order_id for o in orders if o.position_id and o.client_order_id and not o.closing_order}
        positions = [self._pos(p) for p in rec.position]
        positions = [replace(p, client_order_id=p.client_order_id or by_pos.get(p.position_id)) for p in positions]
        for p in positions:
            self._positions[p.position_id] = p
        pending = []
        for o in rec.order:
            info = self._order(o)
            pending.append(PendingOrderInfo(order_id=info.order_id, account_id=self._ref.account_id, instrument_id=info.instrument_id,
                                            direction=info.direction or Direction.LONG,
                                            intent=OrderIntent.CLOSE if info.closing_order else OrderIntent.OPEN,
                                            order_type=info.order_type or OrderType.MARKET, quantity=info.requested_quantity or Decimal(0),
                                            created_at=info.created_at or info.updated_at, client_order_id=info.client_order_id,
                                            label=info.label, position_id=info.position_id))
        deals = []
        for d in deals_raw:
            di = self._deal(d)
            coid = by_pos.get(di.position_id) if di.position_id else None
            deals.append(replace(di, client_order_id=coid) if coid else di)
        return ReconciliationSnapshot(account_id=self._ref.account_id, taken_at=datetime.now(timezone.utc),
                                      positions=tuple(positions), pending_orders=tuple(pending), deals_since=tuple(deals),
                                      deals_window_start=start, orders_since=tuple(orders), orders_window_start=start,
                                      complete=oc and dc)


class CTraderAdapter(BrokerAdapter):
    provider = Provider.CTRADER

    def __init__(self, environment: BrokerEnvironment, *, oauth, host: str | None = None, port: int = PROTOBUF_PORT,
                 ssl_context=None, _allow_loopback_for_tests: bool = False) -> None:
        if environment is BrokerEnvironment.LIVE:
            raise LiveTradingDisabledError("cTrader live is disabled in this build")
        self.environment = environment
        self.host = host or host_for(environment)
        self.port = port
        self.oauth = oauth
        self._ssl = ssl_context
        self._loop_ok = _allow_loopback_for_tests
        self.t = Transport(host=self.host, port=port, on_event=self._on_event, ssl_context=ssl_context,
                           _allow_loopback_for_tests=_allow_loopback_for_tests)
        self.handler: BrokerEventHandler | None = None
        self._accounts: dict[str, CTraderAccount] = {}
        self._refs: dict[str, tuple[BrokerAccountRef, int]] = {}
        self._supervisor: asyncio.Task | None = None

    @classmethod
    def from_vault(cls, vault, tokens, environment: BrokerEnvironment, *, oauth) -> "CTraderAdapter":
        return cls(environment, oauth=oauth)

    def availability(self) -> AdapterAvailability:
        return AdapterAvailability(provider=Provider.CTRADER, available=True, reason="cTrader Open API (DEMO)")

    async def connect(self) -> None:
        await self.t.open()
        await self.t.request(M.ProtoOAApplicationAuthReq(clientId=self.oauth.client_id().reveal(),
                                                         clientSecret=self.oauth.client_secret().reveal()),
                             expect=(M.ProtoOAApplicationAuthRes,))
        if self._supervisor is None:
            self._supervisor = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        """Reconnect with backoff and re-authorise accounts in place."""
        delay = 1.0
        while True:
            await asyncio.sleep(1)
            if self.t.connected.is_set():
                delay = 1.0
                continue
            await self._emit(ConnectionEvent(kind=ConnectionEventKind.DISCONNECTED, occurred_at=datetime.now(timezone.utc),
                                             reason=self.t.closed_reason))
            for a in self._accounts.values():
                a.authorised = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
            try:
                self.t = Transport(host=self.host, port=self.port, on_event=self._on_event, ssl_context=self._ssl,
                                   _allow_loopback_for_tests=self._loop_ok)
                await self.t.open()
                await self.t.request(M.ProtoOAApplicationAuthReq(clientId=self.oauth.client_id().reveal(),
                                                                 clientSecret=self.oauth.client_secret().reveal()),
                                     expect=(M.ProtoOAApplicationAuthRes,))
                for a in self._accounts.values():
                    await a.authorise()
                await self._emit(ConnectionEvent(kind=ConnectionEventKind.CONNECTED, occurred_at=datetime.now(timezone.utc)))
            except Exception:  # noqa: BLE001 - keep retrying with backoff
                continue

    async def close(self) -> None:
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        await self.t.close("adapter closed")

    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self.handler = handler

    async def _emit(self, ev) -> None:
        if self.handler is not None:
            await self.handler(ev)

    async def discover_accounts(self) -> Sequence[BrokerAccountRef]:
        token = await self.oauth.access_token()
        res = await self.t.request(M.ProtoOAGetAccountListByAccessTokenReq(accessToken=token.reveal()),
                                   expect=(M.ProtoOAGetAccountListByAccessTokenRes,))
        can_trade = res.permissionScope == 1
        out = []
        for a in res.ctidTraderAccount:
            aid = str(a.ctidTraderAccountId)
            ref = BrokerAccountRef(provider=Provider.CTRADER, environment=BrokerEnvironment.LIVE if a.isLive else BrokerEnvironment.DEMO,
                                   account_id=aid, display_name=f"cTrader {a.brokerTitleShort or ''} {a.traderLogin}".strip(),
                                   supported_markets=frozenset({MarketType.FOREX}), broker_name=a.brokerTitleShort or None,
                                   can_trade=can_trade and not a.isLive, selectable=not a.isLive,
                                   refusal_reason="live account: not supported in this build" if a.isLive else None)
            self._refs[aid] = (ref, a.ctidTraderAccountId)
            out.append(ref)
        return out

    async def select_account(self, account_id: str) -> CTraderAccount:
        if account_id in self._accounts:
            return self._accounts[account_id]
        if account_id not in self._refs:
            await self.discover_accounts()
        if account_id not in self._refs:
            raise BrokerEnvironmentError("unknown cTrader account")
        ref, ctid = self._refs[account_id]
        if not ref.selectable or ref.environment is not BrokerEnvironment.DEMO:
            raise BrokerEnvironmentError(ref.refusal_reason or "account not selectable")
        acct = CTraderAccount(self, ref, ctid)
        await acct.authorise()
        acct._ref = replace(ref, currency=acct.currency)  # noqa: SLF001
        self._accounts[account_id] = acct
        return acct

    async def _on_event(self, pt: int, msg) -> None:
        if isinstance(msg, M.ProtoOASpotEvent):
            acct = self._by_ctid(msg.ctidTraderAccountId)
            if acct is not None and (q := acct.on_spot(msg)) is not None:
                await self._emit(QuoteEvent(account_id=acct.account.account_id, quote=q))
        elif isinstance(msg, M.ProtoOAExecutionEvent):
            acct = self._by_ctid(msg.ctidTraderAccountId)
            if acct is not None:
                await self._emit(await acct.on_execution(msg))
        elif isinstance(msg, M.ProtoOAAccountsTokenInvalidatedEvent):
            for cid in msg.ctidTraderAccountIds:
                acct = self._by_ctid(cid)
                if acct is not None:
                    acct.authorised = False
                    with contextlib.suppress(Exception):
                        await acct.authorise()  # in place: no new handles, no new workers (T21)
                    await self._emit(ConnectionEvent(kind=ConnectionEventKind.TOKEN_REFRESHED, occurred_at=datetime.now(timezone.utc),
                                                     account_id=acct.account.account_id, reason=msg.reason))
        elif isinstance(msg, M.ProtoOAAccountDisconnectEvent):
            acct = self._by_ctid(msg.ctidTraderAccountId)
            if acct is not None:
                acct.authorised = False
                await self._emit(ConnectionEvent(kind=ConnectionEventKind.ACCOUNT_SESSION_LOST,
                                                 occurred_at=datetime.now(timezone.utc), account_id=acct.account.account_id))
                with contextlib.suppress(Exception):
                    await acct.authorise()
        elif isinstance(msg, M.ProtoOAClientDisconnectEvent):
            await self.t.close(f"server disconnected the application: {msg.reason}")

    def _by_ctid(self, ctid: int) -> CTraderAccount | None:
        for a in self._accounts.values():
            if a.ctid == ctid:
                return a
        return None

