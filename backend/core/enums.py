"""Shared enumerations. These are frozen contracts: packages may add new modules
but must not rename or remove members (request a contract change instead).

All enums are ``StrEnum`` so they serialise to stable strings in JSON, SQLite
and the frontend.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "MarketType",
    "TradingStyle",
    "Provider",
    "Mode",
    "RunKind",
    "BrokerEnvironment",
    "Direction",
    "OrderSide",
    "OrderIntent",
    "OrderType",
    "TimeInForce",
    "OrderOutcome",
    "PositionStatus",
    "Ownership",
    "AccountPositionMode",
    "PnLBasis",
    "CostKind",
    "ExitReason",
    "SessionState",
    "SessionEndReason",
    "SessionOutcome",
    "EMERGENCY_REASONS",
    "MarketStatus",
    "TradingAvailability",
    "TargetStatus",
    "ExecutionEventKind",
    "ConnectionEventKind",
    "CommissionType",
    "FinancingType",
    "StopDistanceUnit",
    "VolumeStepOrigin",
    "DealStatus",
    "OrderHistoryStatus",
    "FigureSource",
    "DecisionOutcome",
    "NoTradeReason",
    "PROVIDER_MARKETS",
    "ENTRY_SIDE",
    "EXIT_SIDE",
]


class MarketType(StrEnum):
    """Asset class of a session (spec section 3)."""

    CRYPTO_SPOT = "CRYPTO_SPOT"
    FOREX = "FOREX"


class TradingStyle(StrEnum):
    """Trading style, independent from market (spec section 3).

    ``INTRADAY`` is labelled "Day Trading" in the UI.
    """

    SCALPING = "SCALPING"
    INTRADAY = "INTRADAY"


class Provider(StrEnum):
    """Execution/data provider. ``SIMULATED`` is the built-in paper venue."""

    BINANCE = "BINANCE"
    CTRADER = "CTRADER"
    OANDA = "OANDA"
    IG = "IG"
    SIMULATED = "SIMULATED"


#: Which markets each provider may serve. Capability discovery narrows this further.
PROVIDER_MARKETS: dict[Provider, frozenset[MarketType]] = {
    Provider.BINANCE: frozenset({MarketType.CRYPTO_SPOT}),
    Provider.CTRADER: frozenset({MarketType.FOREX}),
    Provider.OANDA: frozenset({MarketType.FOREX}),
    Provider.IG: frozenset({MarketType.FOREX}),
    Provider.SIMULATED: frozenset({MarketType.CRYPTO_SPOT, MarketType.FOREX}),
}


class Mode(StrEnum):
    """Session mode (spec section 4 step 3). ``LIVE`` is hard-disabled in this build.

    ``RESEARCH_SIMULATION`` (v1.3 sections 3, 4) executes **unvalidated research
    hypotheses on the PAPER simulator only** - never on broker demo or live.
    It is labelled separately in storage, reports, charts and the UI, its
    results never count as operational or validation evidence, and the
    evidence gate is replaced by the hypothesis predicate (all risk, sizing
    and execution checks still apply)."""

    PAPER = "PAPER"
    BROKER_DEMO = "BROKER_DEMO"
    LIVE = "LIVE"
    RESEARCH_SIMULATION = "RESEARCH_SIMULATION"


class RunKind(StrEnum):
    """Label of any stored result series (v1.3 section 4: backtests, paper
    simulation, broker demo and live stay separately labelled)."""

    BACKTEST = "BACKTEST"
    RESEARCH_SIMULATION = "RESEARCH_SIMULATION"
    PAPER = "PAPER"
    BROKER_DEMO = "BROKER_DEMO"
    LIVE = "LIVE"


class BrokerEnvironment(StrEnum):
    """Physical environment an account/connection belongs to. Never mixed."""

    SIMULATED = "SIMULATED"
    DEMO = "DEMO"
    LIVE = "LIVE"


class Direction(StrEnum):
    """Economic direction of a position. Must be explicit everywhere (spec section 13)."""

    LONG = "LONG"
    SHORT = "SHORT"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


#: Side used to OPEN a position in a direction.
ENTRY_SIDE: dict[Direction, OrderSide] = {Direction.LONG: OrderSide.BUY, Direction.SHORT: OrderSide.SELL}
#: Side used to CLOSE a position in a direction (always via position-specific close).
EXIT_SIDE: dict[Direction, OrderSide] = {Direction.LONG: OrderSide.SELL, Direction.SHORT: OrderSide.BUY}


class OrderIntent(StrEnum):
    """Why an order exists. CLOSE orders must reference a position id (never a
    generic opposite-side order, spec section 13)."""

    OPEN = "OPEN"
    CLOSE = "CLOSE"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"
    MARKET_RANGE = "MARKET_RANGE"


class TimeInForce(StrEnum):
    GOOD_TILL_CANCEL = "GOOD_TILL_CANCEL"
    GOOD_TILL_DATE = "GOOD_TILL_DATE"
    IMMEDIATE_OR_CANCEL = "IMMEDIATE_OR_CANCEL"
    FILL_OR_KILL = "FILL_OR_KILL"


class OrderOutcome(StrEnum):
    """Result of submitting an order. ``UNKNOWN`` (timeout/disconnect mid-order)
    forbids retry until reconciliation resolves it (acceptance test 22)."""

    ACCEPTED = "ACCEPTED"
    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


class PositionStatus(StrEnum):
    OPENING = "OPENING"
    OPEN = "OPEN"
    CLOSING = "CLOSING"
    EXIT_PENDING = "EXIT_PENDING"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


class Ownership(StrEnum):
    """Attribution of a broker position/deal to a session (spec sections 12, 13)."""

    SESSION_OWNED = "SESSION_OWNED"
    OTHER_SESSION = "OTHER_SESSION"
    UNRELATED = "UNRELATED"  # manual or external; must never be touched
    UNKNOWN = "UNKNOWN"  # blocks entries until reconciled


class AccountPositionMode(StrEnum):
    """Netting vs hedging behaviour discovered from the account (spec section 13)."""

    HEDGING = "HEDGING"
    NETTING = "NETTING"
    SPREAD_BETTING = "SPREAD_BETTING"  # reported unsupported until analysed
    SPOT_WALLET = "SPOT_WALLET"  # crypto spot
    UNKNOWN = "UNKNOWN"


class PnLBasis(StrEnum):
    """Whether a broker-reported P&L figure already includes costs (spec section 12)."""

    GROSS = "GROSS"
    NET = "NET"
    UNKNOWN = "UNKNOWN"


class CostKind(StrEnum):
    COMMISSION = "COMMISSION"
    FINANCING = "FINANCING"  # swap / rollover
    CONVERSION = "CONVERSION"
    GUARANTEED_STOP_PREMIUM = "GUARANTEED_STOP_PREMIUM"
    EXCHANGE_FEE = "EXCHANGE_FEE"  # crypto spot trading fee
    OTHER_BROKER_CHARGE = "OTHER_BROKER_CHARGE"


class ExitReason(StrEnum):
    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT = "TAKE_PROFIT"
    MAX_HOLDING_TIME = "MAX_HOLDING_TIME"
    DAILY_FLATTEN = "DAILY_FLATTEN"
    WEEKLY_CLOSE = "WEEKLY_CLOSE"
    SESSION_DEADLINE = "SESSION_DEADLINE"
    TARGET_REACHED = "TARGET_REACHED"
    MAX_SESSION_LOSS = "MAX_SESSION_LOSS"
    MARGIN_PROTECTION = "MARGIN_PROTECTION"
    EVENT_RISK = "EVENT_RISK"
    EMERGENCY = "EMERGENCY"
    PROTECTION_FAILURE = "PROTECTION_FAILURE"  # stop could not be verified on the filled quantity
    USER_REQUEST = "USER_REQUEST"
    BROKER_STOP_OUT = "BROKER_STOP_OUT"
    STRATEGY_SIGNAL = "STRATEGY_SIGNAL"


class SessionState(StrEnum):
    """Session lifecycle (v1.3 section 6). Allowed transitions live in
    ``backend.core.state``. The *observed* lifecycle state is separate from the
    *desired* control state (``backend.core.state.SessionControls``) and from
    the observed broker exposure (``backend.core.state.ObservedExposure``).

    Mapping from the v1.1 contract (revision 2): PREFLIGHT_BLOCKED -> BLOCKED
    (pre-start), STARTING -> RECONCILING (startup reconcile), ACTIVE ->
    RUNNING, DEGRADED -> BLOCKED (post-start, with blocker codes),
    RECONCILIATION_REQUIRED -> RECONCILING, ABORTED -> COMPLETED with
    outcome CANCELLED_BEFORE_START.
    """

    DRAFT = "DRAFT"
    PREFLIGHT = "PREFLIGHT"
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED_ENTRIES = "PAUSED_ENTRIES"
    STOPPING = "STOPPING"
    EXIT_PENDING = "EXIT_PENDING"
    RECONCILING = "RECONCILING"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"


class SessionEndReason(StrEnum):
    """Why the wind-down latch (``SessionControls.stop_requested``) was set.
    This is the *trigger*, not the result: a target crossing latches
    ``TARGET_TRIGGERED``; whether it was achieved is :class:`SessionOutcome`."""

    TARGET_TRIGGERED = "TARGET_TRIGGERED"
    MAX_LOSS_REACHED = "MAX_LOSS_REACHED"
    DEADLINE_REACHED = "DEADLINE_REACHED"
    USER_STOPPED = "USER_STOPPED"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    PROTECTION_FAILURE = "PROTECTION_FAILURE"  # stop attachment failed -> emergency flatten
    FATAL_ERROR = "FATAL_ERROR"
    CANCELLED_BEFORE_START = "CANCELLED_BEFORE_START"


#: Latch reasons that dispatch with emergency (highest) priority.
EMERGENCY_REASONS: frozenset[SessionEndReason] = frozenset(
    {SessionEndReason.EMERGENCY_STOP, SessionEndReason.PROTECTION_FAILURE}
)


class SessionOutcome(StrEnum):
    """Final, reconciled result of a COMPLETED session (v1.3 section 6).

    ``TARGET_ACHIEVED`` only from reconciled net results after closure and
    attributed costs; a target that was crossed on estimates but missed after
    closure is ``TARGET_TRIGGERED_BUT_NOT_ACHIEVED`` (never re-entered to chase
    it). A later fee/financing amendment may change the outcome through an
    auditable ``LedgerAmendment`` (``backend.accounting.base``)."""

    TARGET_ACHIEVED = "TARGET_ACHIEVED"
    TARGET_TRIGGERED_BUT_NOT_ACHIEVED = "TARGET_TRIGGERED_BUT_NOT_ACHIEVED"
    MAX_LOSS_REACHED = "MAX_LOSS_REACHED"
    DEADLINE_REACHED = "DEADLINE_REACHED"
    USER_STOPPED = "USER_STOPPED"
    EMERGENCY_STOPPED = "EMERGENCY_STOPPED"
    FATAL_ERROR_FLATTENED = "FATAL_ERROR_FLATTENED"
    CANCELLED_BEFORE_START = "CANCELLED_BEFORE_START"


class MarketStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    HOLIDAY = "HOLIDAY"
    MAINTENANCE = "MAINTENANCE"
    UNKNOWN = "UNKNOWN"  # treated as closed for entries


class TradingAvailability(StrEnum):
    """Instrument trading mode (cTrader ``tradingMode`` and equivalents)."""

    ENABLED = "ENABLED"
    CLOSE_ONLY = "CLOSE_ONLY"
    DISABLED = "DISABLED"


class TargetStatus(StrEnum):
    """Target evaluation. Only ``ACHIEVED`` counts as success; an estimate that
    reverses on actual closure is ``TRIGGERED_BUT_NOT_ACHIEVED`` (acceptance
    test 25, v1.3 scenario S9). ``UNRESOLVED`` = flat by positions but the
    result cannot be confirmed yet (unconfirmed realised results, stale
    valuation or unresolved order outcomes)."""

    NOT_REACHED = "NOT_REACHED"
    REACHED_ESTIMATED = "REACHED_ESTIMATED"
    ACHIEVED = "ACHIEVED"
    TRIGGERED_BUT_NOT_ACHIEVED = "TRIGGERED_BUT_NOT_ACHIEVED"
    UNRESOLVED = "UNRESOLVED"


class ExecutionEventKind(StrEnum):
    ORDER_ACCEPTED = "ORDER_ACCEPTED"
    ORDER_FILLED = "ORDER_FILLED"
    ORDER_PARTIALLY_FILLED = "ORDER_PARTIALLY_FILLED"
    ORDER_REJECTED = "ORDER_REJECTED"
    ORDER_CANCELLED = "ORDER_CANCELLED"
    ORDER_EXPIRED = "ORDER_EXPIRED"
    ORDER_AMENDED = "ORDER_AMENDED"
    ORDER_CANCEL_REJECTED = "ORDER_CANCEL_REJECTED"
    PROTECTION_CHANGED = "PROTECTION_CHANGED"
    POSITION_CLOSED = "POSITION_CLOSED"
    FINANCING_CHARGED = "FINANCING_CHARGED"
    BALANCE_CHANGE = "BALANCE_CHANGE"  # deposit/withdraw/bonus: never session P&L
    STOP_OUT = "STOP_OUT"
    OTHER = "OTHER"


class ConnectionEventKind(StrEnum):
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    ACCOUNT_AUTHORISED = "ACCOUNT_AUTHORISED"
    ACCOUNT_SESSION_LOST = "ACCOUNT_SESSION_LOST"
    TOKEN_REFRESHED = "TOKEN_REFRESHED"
    REAUTHORISATION_REQUIRED = "REAUTHORISATION_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    MAINTENANCE = "MAINTENANCE"


class CommissionType(StrEnum):
    """Normalised commission rule types (mapped from broker-specific enums)."""

    PER_MILLION_NOTIONAL = "PER_MILLION_NOTIONAL"  # e.g. cTrader USD_PER_MILLION_USD
    PER_LOT = "PER_LOT"  # rate currency given separately
    PERCENTAGE_OF_VALUE = "PERCENTAGE_OF_VALUE"
    QUOTE_CCY_PER_LOT = "QUOTE_CCY_PER_LOT"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"  # strategy blocked if commission must be modelled


class FinancingType(StrEnum):
    PIPS = "PIPS"
    POINTS = "POINTS"
    ANNUAL_PERCENTAGE = "ANNUAL_PERCENTAGE"
    NONE = "NONE"  # crypto spot / swap-free without admin fee
    UNKNOWN = "UNKNOWN"


class StopDistanceUnit(StrEnum):
    PRICE = "PRICE"  # already converted to an absolute price distance
    POINTS = "POINTS"  # unconverted broker points (size UNVERIFIED for cTrader)
    PERCENTAGE = "PERCENTAGE"


class VolumeStepOrigin(StrEnum):
    """Where quantity steps are counted from. ``BOTH`` = satisfy both (safe default
    while cTrader behaviour is UNVERIFIED)."""

    ZERO = "ZERO"
    MINIMUM = "MINIMUM"
    BOTH = "BOTH"


class DealStatus(StrEnum):
    """Status of a broker deal (cTrader ``ProtoOADealStatus`` and equivalents).
    Only FILLED / PARTIALLY_FILLED deals are executions; the ledger and
    TradeStore must refuse to book any other status as a fill."""

    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    REJECTED = "REJECTED"  # incl. cTrader INTERNALLY_REJECTED, MISSED
    ERROR = "ERROR"

    @property
    def is_execution(self) -> bool:
        return self in (DealStatus.FILLED, DealStatus.PARTIALLY_FILLED)


class OrderHistoryStatus(StrEnum):
    """Terminal/current status of a historical order (cTrader ``ProtoOAOrderStatus``)."""

    ACCEPTED = "ACCEPTED"  # working / pending
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"  # may carry partially executed volume
    EXPIRED = "EXPIRED"  # may carry partially executed volume
    UNKNOWN = "UNKNOWN"


class FigureSource(StrEnum):
    """Provenance of a broker account figure (equity, margin used, free margin).

    * ``REPORTED`` - the broker reports the figure directly.
    * ``DERIVED_BROKER_PNL`` - derived only from broker-reported components
      (e.g. cTrader equity = balance + ``netUnrealizedPnL``; margin used = sum
      of ``ProtoOAPosition.usedMargin``), same ``moneyDigits``; never from a
      locally estimated P&L.
    * ``UNAVAILABLE`` - not known; the figure is ``None`` and must not be guessed.
    """

    REPORTED = "REPORTED"
    DERIVED_BROKER_PNL = "DERIVED_BROKER_PNL"
    UNAVAILABLE = "UNAVAILABLE"


class DecisionOutcome(StrEnum):
    """Result of one entry decision cycle (v1.3 section 9 decision log)."""

    ENTRY_APPROVED = "ENTRY_APPROVED"  # passed every gate; an order intent was persisted
    NO_TRADE = "NO_TRADE"  # a valid autonomous outcome, not an error


class NoTradeReason(StrEnum):
    """Plain, stable reasons shown in "why no trade" (v1.3 section 9).
    The first eight are named by v1.3; the rest are the other gates."""

    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    CONFIDENCE_BELOW_THRESHOLD = "CONFIDENCE_BELOW_THRESHOLD"
    NEGATIVE_EXPECTED_VALUE = "NEGATIVE_EXPECTED_VALUE"
    EXCESSIVE_SPREAD = "EXCESSIVE_SPREAD"
    INSUFFICIENT_BUDGET = "INSUFFICIENT_BUDGET"  # sizing: below minimum / margin / leverage cap
    STALE_QUOTE = "STALE_QUOTE"
    SCHEDULE_CLOSED = "SCHEDULE_CLOSED"
    RISK_LIMIT = "RISK_LIMIT"
    NO_SIGNAL = "NO_SIGNAL"
    UNCALIBRATED_SCORE = "UNCALIBRATED_SCORE"
    MODEL_SCOPE_MISMATCH = "MODEL_SCOPE_MISMATCH"
    CALENDAR_UNAVAILABLE = "CALENDAR_UNAVAILABLE"
    EVENT_BLACKOUT = "EVENT_BLACKOUT"
    EXCESSIVE_VOLATILITY = "EXCESSIVE_VOLATILITY"
    CONVERSION_UNAVAILABLE = "CONVERSION_UNAVAILABLE"
    VALUATION_STALE = "VALUATION_STALE"
    CLOCK_UNHEALTHY = "CLOCK_UNHEALTHY"
    MARGIN_HEADROOM = "MARGIN_HEADROOM"
    OWNERSHIP_CONFLICT = "OWNERSHIP_CONFLICT"
    RECONCILIATION_PENDING = "RECONCILIATION_PENDING"
    ENTRIES_PAUSED = "ENTRIES_PAUSED"
    SESSION_STOPPING = "SESSION_STOPPING"
    COOLDOWN_OR_FREQUENCY = "COOLDOWN_OR_FREQUENCY"
    CONCURRENCY_LIMIT = "CONCURRENCY_LIMIT"
    CAPABILITY_MISSING = "CAPABILITY_MISSING"
    LEASE_NOT_HELD = "LEASE_NOT_HELD"
    DATA_QUALITY = "DATA_QUALITY"  # rev 3.1: quote gaps/outliers/invalid quotes, history not warm
