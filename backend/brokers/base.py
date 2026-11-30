"""Provider-neutral broker contracts (spec sections 5, 10-13, 18).

Every venue (Binance spot, cTrader, OANDA, IG, the paper simulator) implements
two objects:

* :class:`BrokerAdapter` - **one connection** to one provider environment
  (lifecycle, application auth, account discovery, the single event handler).
  One instance per ``(provider, environment, connection_id)`` is shared by all
  sessions on that connection.
* :class:`BrokerAccountSession` - an **account-scoped handle** returned by
  :meth:`BrokerAdapter.select_account`. All trading and state methods live
  here, so a second session selecting another account on the same connection
  can never silently retarget the first session's exits/reconciliation.
  Events carry ``account_id``; handlers route by it.

Everything above this layer (sessions, risk, accounting, API) speaks only
these types:

* Quantities are **native units** (base currency units for FX, base asset
  units for crypto) as ``Decimal``. Wire units (cTrader 0.01-unit "cents",
  lots, IG contracts) are converted inside the adapter.
* Prices are ``Decimal`` quantised to ``InstrumentSpec.price_digits``.
* Money is :class:`~backend.core.money.Money` in the stated currency, normally
  the account deposit currency.
* **Every Decimal field of every type here is coerced with ``to_decimal``,
  which rejects ``float``** (raises ``FloatNotAllowedError``), including
  Optional fields, tuples and dict values.
* Adapters never fake success. An adapter that is only a documented interface
  reports ``AdapterAvailability(available=False, ...)`` and raises
  :class:`~backend.core.errors.BrokerUnavailableError` from every operation.
* Exits always use a position-specific close (``close_position``), never a
  generic opposite-side order (spec section 13).
* A request that was **not sent** (e.g. account re-authorising, local
  validation, unsupported option) returns ``REJECTED`` with a code from
  :data:`LOCAL_REJECT_CODES`; ``UNKNOWN`` is reserved for requests that may
  have reached the broker.
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Union

from backend.core.enums import (
    ENTRY_SIDE,
    EXIT_SIDE,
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
    Ownership,
    PnLBasis,
    PositionStatus,
    Provider,
    StopDistanceUnit,
    TimeInForce,
    TradingAvailability,
    VolumeStepOrigin,
)
from backend.core.gates import GateDecision
from backend.core.money import ZERO, Money, to_decimal

__all__ = [
    "REJECT_ACCOUNT_REAUTHORISING",
    "REJECT_POSITION_QUANTITY_CHANGED",
    "REJECT_SLIPPAGE_LIMIT_UNSUPPORTED",
    "REJECT_NOT_SESSION_OWNED",
    "LOCAL_REJECT_CODES",
    "AdapterAvailability",
    "BrokerAccountRef",
    "ProtectionCapabilities",
    "BrokerCapabilities",
    "CapabilityRequirement",
    "missing_capabilities",
    "missing_instrument_capabilities",
    "netting_entry_permitted",
    "WeeklyInterval",
    "HolidaySpec",
    "MaintenanceWindow",
    "TradingScheduleSpec",
    "CommissionRule",
    "FinancingRule",
    "MarginTier",
    "MarginRule",
    "StopDistanceRule",
    "GuaranteedStopRule",
    "InstrumentSpec",
    "Quote",
    "AccountSnapshot",
    "ProtectionSpec",
    "ProtectionAmendment",
    "OrderRequest",
    "OrderResult",
    "PositionInfo",
    "PendingOrderInfo",
    "DealInfo",
    "OrderHistoryInfo",
    "ExecutionEvent",
    "ConnectionEvent",
    "QuoteEvent",
    "BrokerEvent",
    "BrokerEventHandler",
    "ReconciliationSnapshot",
    "order_absence_proven",
    "BrokerAdapter",
    "BrokerAccountSession",
]

#: Local rejection codes: the request was **not sent** to the broker.
REJECT_ACCOUNT_REAUTHORISING = "ACCOUNT_REAUTHORISING"
REJECT_POSITION_QUANTITY_CHANGED = "POSITION_QUANTITY_CHANGED"
REJECT_SLIPPAGE_LIMIT_UNSUPPORTED = "SLIPPAGE_LIMIT_UNSUPPORTED"
REJECT_NOT_SESSION_OWNED = "NOT_SESSION_OWNED"
LOCAL_REJECT_CODES: frozenset[str] = frozenset(
    {
        REJECT_ACCOUNT_REAUTHORISING,
        REJECT_POSITION_QUANTITY_CHANGED,
        REJECT_SLIPPAGE_LIMIT_UNSUPPORTED,
        REJECT_NOT_SESSION_OWNED,
    }
)


def _dec(name: str, value: object, *, positive: bool = False, non_negative: bool = False) -> Decimal:
    d = to_decimal(value)  # type: ignore[arg-type]
    if positive and d <= 0:
        raise ValueError(f"{name} must be > 0")
    if non_negative and d < 0:
        raise ValueError(f"{name} must be >= 0")
    return d


def _coerce_decimal_fields(obj: object) -> None:
    """Coerce every field annotated with ``Decimal`` (incl. ``Decimal | None``,
    ``tuple[Decimal, ...]`` and ``dict[str, Decimal]``) through ``to_decimal``.
    Rejects floats everywhere (hard rule: never float for money/prices/qty)."""
    for f in fields(obj):  # type: ignore[arg-type]
        t = f.type if isinstance(f.type, str) else repr(f.type)
        if "Decimal" not in t:
            continue
        v = getattr(obj, f.name)
        if v is None:
            continue
        if isinstance(v, dict):
            object.__setattr__(obj, f.name, {k: to_decimal(x) for k, x in v.items()})
        elif isinstance(v, (tuple, list)):
            object.__setattr__(obj, f.name, tuple(to_decimal(x) for x in v))
        else:
            object.__setattr__(obj, f.name, to_decimal(v))


# ---------------------------------------------------------------------------
# Availability and accounts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterAvailability:
    """Whether an adapter can be offered at all. Interface-only adapters (OANDA,
    IG, Binance in this build) return ``available=False`` with a reason.
    ``eligibility_confirmed`` must be False until broker/country eligibility has
    been confirmed (spec section 5: do not advertise unconfirmed brokers)."""

    provider: Provider
    available: bool
    reason: str
    eligibility_confirmed: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerAccountRef:
    """An account discovered through the provider's auth (spec section 5).

    ``supported_markets`` lets the Start flow (step 2) list crypto vs forex
    accounts without selecting them; preflight requires it to contain the
    session's market (acceptance test 2). ``selectable`` is False for accounts
    the build refuses (live accounts, spread-betting); ``refusal_reason``
    explains why. Revision 3.1 (minimum API scope): a DEMO account granted
    only the view ("accounts") scope is selectable with ``can_trade=False``;
    it can feed PAPER / RESEARCH_SIMULATION read-only, and preflight blocks
    BROKER_DEMO on it (``TRADING_SCOPE_MISSING``).
    """

    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    display_name: str
    supported_markets: frozenset[MarketType] = frozenset()
    broker_name: str | None = None
    currency: str | None = None
    can_trade: bool = False
    selectable: bool = False
    refusal_reason: str | None = None


# ---------------------------------------------------------------------------
# Capabilities (spec section 5 "Capability discovery")
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ProtectionCapabilities:
    """Broker-native protective order support."""

    attached_stop_loss_on_market: bool  # protection attached at fill (absolute or relative)
    attached_take_profit_on_market: bool
    relative_protection_only_on_market: bool  # cTrader: only relative SL/TP on MARKET
    amend_position_protection: bool
    trailing_stop: bool = False
    guaranteed_stop_available: bool = False
    guaranteed_stop_required: bool = False  # cTrader isLimitedRisk: every order/amend needs GSL


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerCapabilities:
    """Account-level capabilities. Per-instrument facts (min volume, step,
    contract size, precision, margin, stop distance, schedule, commission,
    financing, short selling, GSL fee) are on :class:`InstrumentSpec` and are
    checked by :func:`missing_instrument_capabilities`."""

    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    supported_markets: frozenset[MarketType]
    supported_order_types: frozenset[OrderType]
    long_supported: bool
    short_supported: bool  # account-level; instrument may still forbid shorts
    position_mode: AccountPositionMode
    position_specific_close: bool  # close by position id available
    protection: ProtectionCapabilities
    trading_permitted: bool  # e.g. cTrader accessRights == FULL_ACCESS and SCOPE_TRADE
    amend_pending_orders: bool = False
    slippage_limit_on_market: bool = False  # e.g. OANDA priceBound; False for cTrader MARKET
    expected_margin_query: bool = False  # BrokerAccountSession.expected_margin is supported
    broker_pnl_basis: PnLBasis = PnLBasis.UNKNOWN
    account_currency: str | None = None
    offered_leverage: Decimal | None = None  # informational only; never permission to use it
    discovered_at: datetime | None = None
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class CapabilityRequirement:
    """What a strategy needs from the venue. If any requirement is unmet, that
    strategy is blocked (spec section 5)."""

    market: MarketType
    directions: frozenset[Direction]
    order_types: frozenset[OrderType] = frozenset({OrderType.MARKET})
    attached_stop_loss: bool = True
    attached_take_profit: bool = False
    amend_protection: bool = True  # needed for "fill without SL -> amend immediately"
    position_specific_close: bool = True
    accepts_guaranteed_stop: bool = False  # strategy sizing can use GSL distance + premium
    allowed_position_modes: frozenset[AccountPositionMode] = frozenset(
        {AccountPositionMode.HEDGING, AccountPositionMode.NETTING, AccountPositionMode.SPOT_WALLET}
    )


def missing_capabilities(caps: BrokerCapabilities, req: CapabilityRequirement) -> list[str]:
    """Account-level unmet requirements (empty list = satisfied). Preflight
    must also call :func:`missing_instrument_capabilities` per instrument."""
    missing: list[str] = []
    if req.market not in caps.supported_markets:
        missing.append(f"market {req.market}")
    if Direction.LONG in req.directions and not caps.long_supported:
        missing.append("long positions")
    if Direction.SHORT in req.directions and not caps.short_supported:
        missing.append("short positions")
    for ot in sorted(req.order_types - caps.supported_order_types):
        missing.append(f"order type {ot}")
    if req.attached_stop_loss and not caps.protection.attached_stop_loss_on_market:
        missing.append("attached stop-loss")
    if req.attached_take_profit and not caps.protection.attached_take_profit_on_market:
        missing.append("attached take-profit")
    if req.amend_protection and not caps.protection.amend_position_protection:
        missing.append("amend position protection")
    if caps.protection.guaranteed_stop_required and not req.accepts_guaranteed_stop:
        missing.append("guaranteed stop required by account but not supported by strategy")
    if req.position_specific_close and not caps.position_specific_close:
        missing.append("position-specific close")
    if caps.position_mode not in req.allowed_position_modes:
        missing.append(f"account position mode {caps.position_mode}")
    if not caps.trading_permitted:
        missing.append("trading permission on account/token")
    return missing


def missing_instrument_capabilities(
    spec: "InstrumentSpec", req: CapabilityRequirement, caps: BrokerCapabilities | None = None
) -> list[str]:
    """Per-instrument unmet requirements (cTrader short selling and GSL are
    per symbol). Empty list = this instrument can be traded by the strategy."""
    missing: list[str] = []
    if spec.market_type is not req.market:
        missing.append(f"instrument market {spec.market_type}")
    if Direction.SHORT in req.directions and not spec.short_selling_allowed:
        missing.append("short selling not allowed on instrument")
    if spec.trading_availability is not TradingAvailability.ENABLED:
        missing.append(f"instrument trading {spec.trading_availability}")
    if req.attached_stop_loss and spec.stop_distance is None:
        missing.append("stop-distance rule unknown")
    if spec.commission.commission_type is CommissionType.UNKNOWN:
        missing.append("commission rule unknown")
    if spec.market_type is MarketType.FOREX and spec.margin is None:
        missing.append("margin rule unknown")
    gsl_required = caps is not None and caps.protection.guaranteed_stop_required
    if gsl_required and (spec.guaranteed_stop is None or not req.accepts_guaranteed_stop):
        missing.append("guaranteed stop required but no GSL rule/strategy support")
    return missing


def netting_entry_permitted(
    position_mode: AccountPositionMode,
    instrument_id: str,
    direction: Direction,
    positions: Sequence["PositionInfo"],
) -> GateDecision:
    """Entry gate for account position semantics (spec section 13, acceptance
    test 14). ``positions`` are all open broker positions, already attributed.

    * NETTING: refuse any OPEN on an instrument that has a position not owned
      by this session, **in either direction** (a same-direction order would
      merge into manual/other-session units and destroy attribution; an
      opposite one would reduce or reverse it). Refuse an opposite-direction
      OPEN against this session's own position (would reduce/reverse).
    * HEDGING: allowed (each order opens a separate position; exits are by
      position id). UNKNOWN-ownership positions are blocked by a separate gate.
    * SPOT_WALLET: allowed for LONG only (crypto spot is long-only).
    * SPREAD_BETTING / UNKNOWN: refused.
    """
    gate = "position_semantics"
    if position_mode is AccountPositionMode.HEDGING:
        return GateDecision.allow(gate)
    if position_mode is AccountPositionMode.SPOT_WALLET:
        if direction is Direction.LONG:
            return GateDecision.allow(gate)
        return GateDecision.block(gate, "SPOT_LONG_ONLY", "spot wallets cannot open short positions")
    if position_mode is not AccountPositionMode.NETTING:
        return GateDecision.block(gate, "POSITION_MODE_UNSUPPORTED", f"position mode {position_mode} unsupported")
    for p in positions:
        if p.instrument_id != instrument_id or p.status is PositionStatus.CLOSED:
            continue
        if p.ownership is not Ownership.SESSION_OWNED:
            return GateDecision.block(
                gate, "NETTING_NON_SESSION_POSITION",
                f"netting account holds a {p.ownership} position on {instrument_id}; an entry would merge with it",
            )
        if p.direction is not direction:
            return GateDecision.block(
                gate, "NETTING_WOULD_REVERSE",
                f"opposite-direction entry would reduce/reverse session position {p.position_id}",
            )
    return GateDecision.allow(gate)


# ---------------------------------------------------------------------------
# Instrument metadata
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class WeeklyInterval:
    """Open interval within a week, in seconds from Sunday 00:00 in the
    schedule's timezone. Start inclusive, end exclusive (cTrader convention)."""

    start_second: int
    end_second: int

    def __post_init__(self) -> None:
        if not (0 <= self.start_second < self.end_second <= 7 * 86400):
            raise ValueError("invalid weekly interval")


@dataclass(frozen=True, slots=True, kw_only=True)
class HolidaySpec:
    name: str
    holiday_date: date
    recurring_yearly: bool
    timezone: str
    start_second: int | None = None  # None = whole day closed
    end_second: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MaintenanceWindow:
    """A planned or broker-announced maintenance period (spec section 9
    "Persist: maintenance periods"). Maintenance closes entries; the next
    forced exit must be before ``start``. ``end`` may be provisional (cTrader
    reports ``maintenanceEndTimestamp`` at runtime)."""

    start: datetime
    end: datetime
    source: str  # e.g. "ctrader:ProtoOAAccountDisconnectEvent", "broker-notice"

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("maintenance end must be after start")


@dataclass(frozen=True, slots=True, kw_only=True)
class TradingScheduleSpec:
    """Broker-declared trading schedule. ``timezone`` should be an IANA name;
    adapters must map/validate it (cTrader ``scheduleTimeZone`` format is
    UNVERIFIED). Crypto spot venues use ``always_open=True``."""

    timezone: str
    weekly_intervals: tuple[WeeklyInterval, ...] = ()
    holidays: tuple[HolidaySpec, ...] = ()
    maintenance: tuple[MaintenanceWindow, ...] = ()
    always_open: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class CommissionRule:
    """Normalised commission rule (spec section 11). ``rate`` meaning depends on
    ``commission_type``; ``rate_currency`` names the currency of a per-lot or
    per-million rate. ``minimum`` is the minimum charge per fill."""

    commission_type: CommissionType
    rate: Decimal
    rate_currency: str | None = None
    minimum: Money | None = None
    charged_per_side: bool = True  # charged on open and on close

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", _dec("rate", self.rate, non_negative=True))


@dataclass(frozen=True, slots=True, kw_only=True)
class FinancingRule:
    """Swap/rollover rule (spec sections 5, 8). Rates are in units implied by
    ``financing_type``. ``rollover_time_utc_minutes`` is broker-declared."""

    financing_type: FinancingType
    long_rate: Decimal = ZERO
    short_rate: Decimal = ZERO
    triple_charge_weekday: int | None = None  # 0=Monday .. 6=Sunday
    rollover_time_utc_minutes: int | None = None
    swap_free_admin_fee: Money | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class MarginTier:
    """Dynamic-leverage tier: positions up to ``volume_up_to`` native units (in
    the tier currency's notional, as the broker defines it) use ``margin_rate``."""

    volume_up_to: Decimal
    margin_rate: Decimal

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class MarginRule:
    """Margin requirement. ``initial_margin_rate`` is margin / notional (e.g.
    0.0333 for 1:30) for flat-rate venues; ``tiers`` (ascending) describe
    dynamic leverage (cTrader ``leverageId`` -> ``GetDynamicLeverageByIDReq``).

    If both are absent the margin must come from the broker
    (:meth:`BrokerAccountSession.expected_margin`, cTrader ``ExpectedMarginReq``)
    via ``SizingRequest.broker_expected_margin``; without that, sizing blocks
    with ``MARGIN_UNKNOWN``."""

    initial_margin_rate: Decimal | None
    margin_currency: str | None = None
    tiers: tuple[MarginTier, ...] = ()

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        bounds = [t.volume_up_to for t in self.tiers]
        if bounds != sorted(bounds):
            raise ValueError("margin tiers must be ascending")

    @property
    def tiered(self) -> bool:
        return bool(self.tiers)


@dataclass(frozen=True, slots=True, kw_only=True)
class StopDistanceRule:
    """Minimum protective-order distances. ``verified`` is False while the unit
    conversion is unconfirmed (cTrader "points"); sizing then applies
    ``conservative_min_distance``."""

    min_stop_loss_distance: Decimal
    min_take_profit_distance: Decimal
    unit: StopDistanceUnit
    verified: bool
    conservative_min_distance: Decimal | None = None  # absolute price distance

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class GuaranteedStopRule:
    min_distance: Decimal  # absolute price distance
    premium_description: str

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class InstrumentSpec:
    """Broker-resolved instrument definition. Never assume symbols, ids or units
    are identical across providers/accounts (spec sections 6, 11)."""

    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    broker_instrument_id: str  # e.g. cTrader symbolId as string; per account/server
    broker_symbol: str  # broker display/name, e.g. "EURUSD"
    canonical_symbol: str  # UltronV2 canonical name, e.g. "EURUSD", "BTCUSDT"
    market_type: MarketType
    base_currency: str
    quote_currency: str
    price_digits: int
    pip_size: Decimal | None  # None for crypto
    contract_size: Decimal  # native units per lot (lot equivalent display only)
    min_quantity: Decimal
    max_quantity: Decimal | None
    quantity_step: Decimal
    step_origin: VolumeStepOrigin
    trading_availability: TradingAvailability
    short_selling_allowed: bool
    schedule: TradingScheduleSpec
    commission: CommissionRule
    financing: FinancingRule
    margin: MarginRule | None  # None for unleveraged spot
    stop_distance: StopDistanceRule | None
    guaranteed_stop: GuaranteedStopRule | None = None
    pnl_conversion_fee_rate: Decimal = ZERO  # fraction of realised gross profit
    max_exposure: Decimal | None = None  # unit UNVERIFIED for cTrader; informational
    as_of: datetime | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        object.__setattr__(self, "min_quantity", _dec("min_quantity", self.min_quantity, positive=True))
        object.__setattr__(self, "quantity_step", _dec("quantity_step", self.quantity_step, positive=True))
        object.__setattr__(self, "contract_size", _dec("contract_size", self.contract_size, positive=True))
        if self.max_quantity is not None and self.max_quantity < self.min_quantity:
            raise ValueError("max_quantity < min_quantity")
        if self.price_digits < 0:
            raise ValueError("price_digits must be >= 0")

    @property
    def price_tick(self) -> Decimal:
        return Decimal(1).scaleb(-self.price_digits)


# ---------------------------------------------------------------------------
# Prices and account state
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Quote:
    """Executable top-of-book. Adapters emit a Quote only once both sides are
    known (cTrader spot events may carry one side; merge with last known).
    ``bid_size``/``ask_size`` are available liquidity at the top of book in
    native units, or ``None`` when the venue does not provide depth (cTrader
    spot events do not; depth needs ``SubscribeDepthQuotesReq``)."""

    instrument_id: str
    bid: Decimal
    ask: Decimal
    time: datetime  # broker/source timestamp
    received_at: datetime  # local receipt time (staleness)
    bid_size: Decimal | None = None
    ask_size: Decimal | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        object.__setattr__(self, "bid", _dec("bid", self.bid, positive=True))
        object.__setattr__(self, "ask", _dec("ask", self.ask, positive=True))
        if self.ask < self.bid:
            raise ValueError("crossed quote: ask < bid")

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    def entry_price(self, direction: Direction) -> Decimal:
        """Executable price to OPEN: long buys at ask, short sells at bid."""
        return self.ask if direction is Direction.LONG else self.bid

    def exit_price(self, direction: Direction) -> Decimal:
        """Executable price to CLOSE: long sells at bid, short buys at ask (spec section 12)."""
        return self.bid if direction is Direction.LONG else self.ask

    def age(self, now: datetime) -> timedelta:
        return now - self.received_at


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountSnapshot:
    """Broker account state. Stored separately from session allocation/equity
    (spec section 10). ``equity`` is the broker's whole-account figure and is
    never used directly as session equity (spec section 12).

    Each derived figure carries a :class:`FigureSource`. cTrader has no
    account ``equity``/``usedMargin`` fields: the adapter reports
    ``DERIVED_BROKER_PNL`` (equity = balance + broker ``netUnrealizedPnL``;
    margin used = sum of position ``usedMargin`` / ``MarginChangedEvent``;
    free margin = equity - margin used), with the same ``moneyDigits``. A
    figure is ``None`` exactly when its source is ``UNAVAILABLE``.
    """

    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    currency: str
    cash_balance: Money
    equity: Money | None
    margin_used: Money | None
    free_margin: Money | None
    as_of: datetime
    equity_source: FigureSource = FigureSource.UNAVAILABLE
    margin_used_source: FigureSource = FigureSource.UNAVAILABLE
    free_margin_source: FigureSource = FigureSource.UNAVAILABLE
    balance_version: int | None = None
    offered_leverage: Decimal | None = None
    asset_balances: dict[str, Decimal] = field(default_factory=dict)  # crypto spot wallets

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        for name in ("equity", "margin_used", "free_margin"):
            value = getattr(self, name)
            source = getattr(self, f"{name}_source")
            if (value is None) != (source is FigureSource.UNAVAILABLE):
                raise ValueError(f"{name} must be None exactly when {name}_source is UNAVAILABLE")


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ProtectionSpec:
    """Protective levels for an entry.

    * **MARKET entries:** ``stop_loss_distance`` / ``take_profit_distance``
      (positive absolute price distances from the fill) are **authoritative**;
      they are exactly what :class:`~backend.risk.base.PositionSizer` used for
      loss per unit. cTrader accepts only relative SL/TP on MARKET orders,
      measured from the fill, so slippage moves the absolute SL level. The
      adapter rounds the distance **up** to ``price_tick`` (never shrinking the
      stop) before encoding. ``stop_loss``/``take_profit`` absolute levels on a
      MARKET entry are informational (quote-time estimate) only.
    * **Pending entries (LIMIT/STOP/STOP_LIMIT):** absolute levels are
      authoritative.
    * Verification on fill: ``|fill - actual SL| >= stop_loss_distance`` (minus
      nothing); equality with the absolute estimate is *not* required.
    """

    stop_loss_distance: Decimal | None = None
    take_profit_distance: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    guaranteed: bool = False
    trailing: bool = False

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        for name in ("stop_loss_distance", "take_profit_distance", "stop_loss", "take_profit"):
            v = getattr(self, name)
            if v is not None and v <= 0:
                raise ValueError(f"{name} must be > 0")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProtectionAmendment:
    """Absolute SL/TP for an open session-owned position.

    * ``stop_loss`` is **mandatory**: protection on a session-owned position can
      never be cleared through this contract.
    * ``take_profit=None`` means *keep the current TP*; the adapter re-sends the
      current broker TP (cTrader may clear an omitted field - UNVERIFIED).
      Only ``clear_take_profit=True`` removes it.
    * ``guaranteed`` must be True on accounts with ``guaranteed_stop_required``.
    """

    stop_loss: Decimal
    take_profit: Decimal | None = None
    clear_take_profit: bool = False
    guaranteed: bool = False
    trailing: bool = False

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        if self.stop_loss <= 0:
            raise ValueError("stop_loss must be > 0")
        if self.clear_take_profit and self.take_profit is not None:
            raise ValueError("clear_take_profit conflicts with a take_profit value")


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRequest:
    """A request to the venue.

    * ``client_order_id`` is unique per submission and is the idempotency key
      for OPEN orders (see :mod:`backend.core.ids`). Retries after
      reconciliation use a new id.
    * ``intent=CLOSE`` requires ``position_id`` and is executed via
      :meth:`BrokerAccountSession.close_position`; adapters must reject CLOSE
      without it.
    * ``direction`` is the position's direction (LONG/SHORT) for both OPEN and
      CLOSE; :attr:`side` derives BUY/SELL.
    * Slippage: ``MARKET_RANGE`` requires ``base_price`` and ``max_slippage``.
      Plain ``MARKET`` with ``max_slippage`` is honoured only if
      ``BrokerCapabilities.slippage_limit_on_market``; otherwise the adapter
      returns REJECTED(``SLIPPAGE_LIMIT_UNSUPPORTED``) without sending, never
      silently ignores it. Sizing always uses the configured slippage
      allowance for plain MARKET orders.
    """

    client_order_id: str
    session_id: str
    account_id: str
    instrument_id: str
    canonical_symbol: str
    intent: OrderIntent
    direction: Direction
    order_type: OrderType
    quantity: Decimal  # native units
    created_at: datetime
    time_in_force: TimeInForce = TimeInForce.IMMEDIATE_OR_CANCEL
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    base_price: Decimal | None = None  # MARKET_RANGE reference price
    protection: ProtectionSpec | None = None
    position_id: str | None = None
    label: str | None = None
    max_slippage: Decimal | None = None  # absolute price distance
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        object.__setattr__(self, "quantity", _dec("quantity", self.quantity, positive=True))
        if self.intent is OrderIntent.CLOSE and not self.position_id:
            raise ValueError("CLOSE orders must reference a position_id (no generic opposite orders)")
        if self.intent is OrderIntent.CLOSE and self.protection is not None:
            raise ValueError("CLOSE orders do not carry protection")
        if self.order_type in (OrderType.MARKET, OrderType.MARKET_RANGE) and (
            self.limit_price is not None or self.stop_price is not None
        ):
            raise ValueError("MARKET orders take no limit/stop price")
        if self.order_type is OrderType.MARKET_RANGE and (self.base_price is None or self.max_slippage is None):
            raise ValueError("MARKET_RANGE requires base_price and max_slippage")
        if self.order_type is not OrderType.MARKET_RANGE and self.base_price is not None:
            raise ValueError("base_price is only valid for MARKET_RANGE")
        if self.max_slippage is not None and self.max_slippage <= 0:
            raise ValueError("max_slippage must be > 0")
        if self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT) and self.limit_price is None:
            raise ValueError("limit price required")
        if self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT) and self.stop_price is None:
            raise ValueError("stop price required")
        p = self.protection
        if p is not None and self.order_type in (OrderType.MARKET, OrderType.MARKET_RANGE):
            if p.stop_loss is not None and p.stop_loss_distance is None:
                raise ValueError("MARKET entries must state stop_loss_distance (authoritative)")
            if p.take_profit is not None and p.take_profit_distance is None:
                raise ValueError("MARKET entries must state take_profit_distance (authoritative)")
        if p is not None and self.order_type in (OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT):
            if p.stop_loss_distance is not None and p.stop_loss is None:
                raise ValueError("pending entries must state absolute stop_loss")

    @property
    def side(self) -> OrderSide:
        return ENTRY_SIDE[self.direction] if self.intent is OrderIntent.OPEN else EXIT_SIDE[self.direction]


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderResult:
    """Synchronous outcome of a submission/amend/cancel/close.

    ``UNKNOWN`` (timeout, disconnect, ambiguous error) means the request may
    or may not have taken effect at the broker: the caller must enter
    ``RECONCILING`` (the intent goes UNKNOWN) and must not resend (acceptance test 22).
    A request that was never sent is ``REJECTED`` with a code in
    :data:`LOCAL_REJECT_CODES`. ``stop_loss``/``take_profit`` are the
    **actual** broker levels after the fill/amend, when known.
    """

    client_order_id: str | None
    outcome: OrderOutcome
    received_at: datetime
    broker_order_id: str | None = None
    position_id: str | None = None
    filled_quantity: Decimal = ZERO
    average_fill_price: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    protection_confirmed: bool | None = None  # None = not applicable/unknown
    error_code: str | None = None  # broker enum *name* string, never a number
    error_message: str | None = None
    retry_after_seconds: int | None = None
    sent_to_broker: bool = True

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        if self.outcome is OrderOutcome.UNKNOWN and not self.sent_to_broker:
            raise ValueError("an unsent request cannot have an UNKNOWN outcome")

    @property
    def requires_reconciliation(self) -> bool:
        return self.outcome is OrderOutcome.UNKNOWN


# ---------------------------------------------------------------------------
# Positions, pending orders, deals and order history
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionInfo:
    """Broker position with ownership attribution. ``ownership`` is assigned by
    reconciliation (backend/execution), not trusted from the broker. Positions
    that are not ``SESSION_OWNED`` must never be modified or closed."""

    position_id: str
    account_id: str
    instrument_id: str
    canonical_symbol: str
    direction: Direction
    quantity: Decimal
    entry_price: Decimal  # VWAP
    opened_at: datetime
    status: PositionStatus
    ownership: Ownership = Ownership.UNKNOWN
    session_id: str | None = None
    client_order_id: str | None = None
    label: str | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    guaranteed_stop: bool = False
    accrued_financing: Money | None = None  # cumulative; signed as a charge (+ = cost), rev 3.1 financing_cost_delta
    accrued_commission: Money | None = None
    used_margin: Money | None = None
    broker_unrealized_pnl: Money | None = None
    broker_pnl_basis: PnLBasis = PnLBasis.UNKNOWN

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingOrderInfo:
    order_id: str
    account_id: str
    instrument_id: str
    direction: Direction
    intent: OrderIntent
    order_type: OrderType
    quantity: Decimal
    created_at: datetime
    ownership: Ownership = Ownership.UNKNOWN
    client_order_id: str | None = None
    label: str | None = None
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    position_id: str | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class DealInfo:
    """A broker deal. Only ``status.is_execution`` deals are fills; ledger and
    TradeStore refuse others. ``quantity`` is the **executed** quantity
    (cTrader ``filledVolume``/100); ``requested_quantity`` is informational.

    Cost mapping (never deduct twice, spec section 12):

    * ``commission`` = the commission charged **by this fill only** (cTrader
      ``ProtoOADeal.commission``).
    * ``financing`` = financing charged **by this deal only** (normally None on
      fills; swap is booked as the delta of the position's cumulative
      ``accrued_financing`` - ``backend.accounting.base.financing_cost_delta``).
    * ``closed_portion_commission`` / ``closed_portion_financing`` (cTrader
      ``closePositionDetail.commission``/``swap``) cover the closed portion
      *including* amounts already booked on earlier deals/events; they are
      informational, included in ``broker_reported_pnl`` when its basis is NET,
      and must never be booked as separate costs.
    * ``broker_reported_pnl`` + ``pnl_basis``: GROSS or NET. cTrader stays GROSS
      until the balanceVersion delta check is verified on a demo account.

    Costs are signed as *charges* (positive = cost to the account) after
    adapter normalisation; ``None`` = not reported. Cost idempotency key is
    ``(kind, deal_id)``.
    """

    deal_id: str
    order_id: str | None
    position_id: str | None
    account_id: str
    instrument_id: str
    canonical_symbol: str
    direction: Direction  # direction of the *position* this deal affects
    side: OrderSide
    is_closing: bool
    status: DealStatus
    quantity: Decimal  # executed quantity
    execution_price: Decimal
    executed_at: datetime
    requested_quantity: Decimal | None = None
    commission: Money | None = None
    financing: Money | None = None
    conversion_fee: Money | None = None
    closed_portion_commission: Money | None = None
    closed_portion_financing: Money | None = None
    broker_reported_pnl: Money | None = None
    pnl_basis: PnLBasis = PnLBasis.UNKNOWN
    balance_after: Money | None = None
    balance_version: int | None = None
    client_order_id: str | None = None  # cTrader deals do not carry it; joined via order history
    label: str | None = None
    ownership: Ownership = Ownership.UNKNOWN
    session_id: str | None = None
    quote_to_account_rate: Decimal | None = None  # broker rate at execution, if given
    is_stop_out: bool = False

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)
        if self.status.is_execution and self.quantity <= 0:
            raise ValueError("executed deals must have quantity > 0")


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderHistoryInfo:
    """A historical broker order (cTrader ``ProtoOAOrder`` from
    ``OrderListReq``/``OrderDetailsReq``). This is the only cTrader record that
    carries ``clientOrderId``, so it is what proves an UNKNOWN entry absent or
    present (acceptance test 22)."""

    order_id: str
    account_id: str
    instrument_id: str
    status: OrderHistoryStatus
    updated_at: datetime
    client_order_id: str | None = None
    label: str | None = None
    position_id: str | None = None
    direction: Direction | None = None
    order_type: OrderType | None = None
    requested_quantity: Decimal | None = None
    executed_quantity: Decimal = ZERO
    closing_order: bool = False
    is_stop_out: bool = False
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        _coerce_decimal_fields(self)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionEvent:
    """Normalised execution event (cTrader ExecutionEvent/OrderErrorEvent etc.)."""

    kind: ExecutionEventKind
    account_id: str
    occurred_at: datetime
    client_order_id: str | None = None
    order_id: str | None = None
    position: PositionInfo | None = None
    deal: DealInfo | None = None
    order: OrderHistoryInfo | None = None
    is_server_event: bool = False  # e.g. stop-out
    error_code: str | None = None
    raw_type: str | None = None  # provider-specific type name for audit


@dataclass(frozen=True, slots=True, kw_only=True)
class ConnectionEvent:
    kind: ConnectionEventKind
    occurred_at: datetime
    account_id: str | None = None  # None = whole connection
    reason: str | None = None
    retry_after_seconds: int | None = None
    maintenance: MaintenanceWindow | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class QuoteEvent:
    account_id: str
    quote: Quote


BrokerEvent = Union[ExecutionEvent, ConnectionEvent, QuoteEvent]
BrokerEventHandler = Callable[[BrokerEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciliationSnapshot:
    """Broker truth used to reconcile local state after start/reconnect/unknown
    outcome. Ownership on records is UNKNOWN until the execution layer
    attributes them.

    ``orders_since`` is the order history from ``orders_window_start`` (cTrader
    ``OrderListReq``, narrowing the window while ``hasMore``). ``complete`` is
    False if **either** deal or order history paging was truncated/failed; the
    session then stays in RECONCILING.
    """

    account_id: str
    taken_at: datetime
    positions: tuple[PositionInfo, ...]
    pending_orders: tuple[PendingOrderInfo, ...]
    deals_since: tuple[DealInfo, ...]
    deals_window_start: datetime | None
    orders_since: tuple[OrderHistoryInfo, ...]
    orders_window_start: datetime | None
    complete: bool


def order_absence_proven(snapshot: ReconciliationSnapshot, client_order_id: str, created_at: datetime) -> bool:
    """True only if a **complete** snapshot whose order-history window starts at
    or before ``created_at`` contains no order, pending order or position with
    ``client_order_id`` (acceptance test 22). Only then may an UNKNOWN entry
    be retried, with a *new* client_order_id. Deals and positions alone can
    never prove absence (an order may fill and be stopped out while
    disconnected, leaving only deals that do not carry the id)."""
    if not snapshot.complete or snapshot.orders_window_start is None:
        return False
    if snapshot.orders_window_start > created_at or snapshot.taken_at <= created_at:
        return False
    if any(o.client_order_id == client_order_id for o in snapshot.orders_since):
        return False
    if any(o.client_order_id == client_order_id for o in snapshot.pending_orders):
        return False
    if any(p.client_order_id == client_order_id for p in snapshot.positions):
        return False
    return True


# ---------------------------------------------------------------------------
# Adapter interfaces
# ---------------------------------------------------------------------------


class BrokerAdapter(abc.ABC):
    """One connection to one provider environment (shared by the sessions on
    it). It owns transport, application auth, token refresh and the event
    handler, and hands out account-scoped :class:`BrokerAccountSession`
    handles. Implementations must:

    * call :func:`backend.core.safety.assert_environment_permitted` before
      opening any network connection (Live is hard-disabled);
    * never mix environments (demo vs live) on one instance;
    * convert all wire numerics to ``Decimal`` at the boundary;
    * return ``OrderOutcome.UNKNOWN`` instead of guessing on timeouts;
    * while an account re-authorisation is pending (e.g. after
      ``AccountsTokenInvalidatedEvent``), hold or refuse trading calls with
      REJECTED(``ACCOUNT_REAUTHORISING``) - never UNKNOWN for an unsent request;
    * re-authorise accounts in place after reconnect/refresh: the same
      ``BrokerAccountSession`` objects stay valid; no new workers are created.
    """

    provider: Provider
    environment: BrokerEnvironment

    # lifecycle -----------------------------------------------------------
    @abc.abstractmethod
    def availability(self) -> AdapterAvailability:
        """Static availability/eligibility of this adapter in this build."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Open transport and authenticate the application (no account yet)."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Close transport and stop background tasks. Idempotent."""

    @abc.abstractmethod
    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        """Register the single consumer of quote/execution/connection events
        for this connection. Events carry ``account_id``; the consumer routes."""

    # accounts --------------------------------------------------------------
    @abc.abstractmethod
    async def discover_accounts(self) -> Sequence[BrokerAccountRef]:
        """List accounts authorised for this connection (no implicit selection)."""

    @abc.abstractmethod
    async def select_account(self, account_id: str) -> "BrokerAccountSession":
        """Explicitly authorise ``account_id`` (after the user chose it) and
        return its handle. Calling it again for the same account returns the
        same handle; other accounts' handles are unaffected. Must refuse
        non-selectable accounts (live, view-only) with BrokerEnvironmentError /
        CapabilityUnavailableError."""


class BrokerAccountSession(abc.ABC):
    """Account-scoped trading/state handle. Every method acts on
    :attr:`account` only."""

    @property
    @abc.abstractmethod
    def account(self) -> BrokerAccountRef: ...

    @abc.abstractmethod
    async def capabilities(self) -> BrokerCapabilities: ...

    @abc.abstractmethod
    async def account_snapshot(self) -> AccountSnapshot: ...

    # instruments & quotes ---------------------------------------------------
    @abc.abstractmethod
    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        """Map canonical names to this account's instruments. Unresolvable
        names are absent from the result (preflight blocks them)."""

    @abc.abstractmethod
    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        """Subscribe to bid/ask; quotes arrive as :class:`QuoteEvent`."""

    @abc.abstractmethod
    async def unsubscribe_quotes(self, instrument_ids: Sequence[str]) -> None: ...

    @abc.abstractmethod
    def last_quote(self, instrument_id: str) -> Quote | None:
        """Last complete quote, or None. Callers check staleness."""

    @abc.abstractmethod
    async def expected_margin(
        self, instrument_id: str, direction: Direction, quantities: Sequence[Decimal]
    ) -> dict[Decimal, Money]:
        """Broker-computed initial margin per quantity in the account currency
        (cTrader ``ExpectedMarginReq``: buyMargin/sellMargin). Raises
        CapabilityUnavailableError if unsupported (``expected_margin_query``)."""

    # trading ---------------------------------------------------------------
    @abc.abstractmethod
    async def place_order(self, request: OrderRequest) -> OrderResult:
        """Submit an OPEN order. CLOSE requests must use ``close_position``."""

    @abc.abstractmethod
    async def amend_order(
        self,
        order_id: str,
        *,
        limit_price: Decimal | None = None,
        stop_price: Decimal | None = None,
        quantity: Decimal | None = None,
        expires_at: datetime | None = None,
    ) -> OrderResult:
        """Amend a pending session-owned order (None = unchanged)."""

    @abc.abstractmethod
    async def amend_protection(self, position_id: str, protection: ProtectionAmendment) -> OrderResult:
        """Set absolute SL (mandatory) and TP (see :class:`ProtectionAmendment`)."""

    @abc.abstractmethod
    async def cancel_order(self, order_id: str) -> OrderResult: ...

    @abc.abstractmethod
    async def close_position(
        self,
        position_id: str,
        quantity: Decimal,
        *,
        expected_position_quantity: Decimal,
        local_ref: str,
    ) -> OrderResult:
        """Position-specific close; never a generic opposite order.

        Idempotency: cTrader ``ClosePositionReq`` carries only
        ``{positionId, volume}``, so no client id reaches the broker. The
        idempotency key is ``(position_id, expected_position_quantity,
        quantity)``; ``local_ref`` is a **local audit key only**. If the
        adapter's latest known position quantity differs from
        ``expected_position_quantity`` it returns
        REJECTED(``POSITION_QUANTITY_CHANGED``) without sending. After an
        UNKNOWN close the exit manager must reconcile - re-read the position's
        current quantity and the closing deals for ``position_id`` after the
        request time - and recompute the close quantity; it never resends the
        original request (a partial-close resend could over-close).
        """

    # state & history ---------------------------------------------------------
    @abc.abstractmethod
    async def open_positions(self) -> Sequence[PositionInfo]: ...

    @abc.abstractmethod
    async def pending_orders(self) -> Sequence[PendingOrderInfo]: ...

    @abc.abstractmethod
    async def deals(self, start: datetime, end: datetime) -> Sequence[DealInfo]:
        """Deals in ``[start, end)``; adapters page internally (cTrader: narrow
        the window while ``hasMore``) and raise if history is incomplete."""

    @abc.abstractmethod
    async def find_order(self, client_order_id: str, since: datetime) -> OrderHistoryInfo | None:
        """Look up an order by client id in history from ``since``. ``None`` is
        **not** an absence proof unless the lookup was complete; prefer
        :func:`order_absence_proven` on a full :meth:`reconcile` snapshot.
        Raises if history could not be fetched completely."""

    @abc.abstractmethod
    async def reconcile(self, history_since: datetime | None) -> ReconciliationSnapshot:
        """Fetch positions, pending orders, deals and order history since the
        watermark."""
