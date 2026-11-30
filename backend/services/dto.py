"""API data-transfer objects shared by WP-D (produces them), WP-F (serves them)
and WP-G (mirrors them in ``frontend/src/api/types.ts``). Frozen contract.

Serialisation rules: Decimal and Money amounts serialise as **decimal strings**
(pydantic default for Decimal; ``Money`` -> ``{"amount": "10.00", "currency":
"USD"}``); timestamps are ISO-8601 UTC; enums are their string values. Inputs
refuse JSON floats (``StrictDecimal``). The frontend never does arithmetic on
JS numbers for money.

Mode separation (spec section 16): every history/performance DTO carries the
mode it belongs to, and :class:`HistoryQuery` *requires* a mode, so the API
cannot return an unlabelled cross-mode aggregate. RESEARCH_SIMULATION is its
own mode and is labelled as unvalidated research everywhere.

v1.3 section 9 additions: readiness panel (one row per category with cause
and next action), decision log ("why no trade"), performance statistics
derived from the **same ledger** as the totals with freshness and mode,
zero-denominator safety (rates are ``None``, never a fabricated 0%/100%),
explicit stale flags, and a :class:`ScreenState` for loading / disconnected /
stale / empty / blocked / EXIT_PENDING screens. The three readiness flags
(operational, model validity, live permission) are shown separately.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.config.schema import (
    ChangeDirection,
    FieldChange,
    PreflightResult,
    ReadinessFlags,
    SessionConfig,
    StrictDecimal,
)
from backend.core.enums import (
    BrokerEnvironment,
    Direction,
    FigureSource,
    MarketStatus,
    MarketType,
    Mode,
    Ownership,
    PositionStatus,
    Provider,
    SessionEndReason,
    SessionOutcome,
    SessionState,
    TargetStatus,
    TradingStyle,
)
from backend.core.money import Money
from backend.core.ports import NotificationLevel
from backend.sessions.base import DecisionRecord, ReadinessPanel

__all__ = [
    "ModeAvailability",
    "ProviderView",
    "MarketView",
    "ConnectionStatus",
    "ConnectionView",
    "OAuthStart",
    "AccountView",
    "DraftView",
    "DraftEdit",
    "StartResult",
    "BannerKind",
    "Banner",
    "HeaderBadges",
    "PrimaryMetrics",
    "ForexRiskPanel",
    "PositionRow",
    "TimingView",
    "NotificationView",
    "EquityPoint",
    "ScreenState",
    "FreshnessView",
    "ControlsView",
    "ExposureView",
    "PerformanceStats",
    "OutcomeView",
    "RunningChangeView",
    "DashboardState",
    "SessionSummary",
    "HistoryQuery",
    "HistoryRow",
    "HistoryTotals",
    "HistoryResult",
]


class _Dto(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)


# -- markets, providers, connections, accounts -----------------------------------


class ModeAvailability(_Dto):
    mode: Mode
    enabled: bool
    reason: str | None = None  # LIVE: "disabled in this build"


class ProviderView(_Dto):
    provider: Provider
    markets: tuple[MarketType, ...]
    available: bool
    reason: str
    eligibility_confirmed: bool
    modes: tuple[ModeAvailability, ...]


class MarketView(_Dto):
    market_type: MarketType
    label: str  # "Crypto" / "Forex"
    providers: tuple[ProviderView, ...]


class ConnectionStatus(StrEnum):
    OK = "OK"
    CONNECTING = "CONNECTING"
    DEGRADED = "DEGRADED"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"  # UI: "Reconnect broker"
    DISCONNECTED = "DISCONNECTED"
    UNAVAILABLE = "UNAVAILABLE"


class ConnectionView(_Dto):
    """Never carries tokens, secrets, codes or token-endpoint URLs."""

    connection_id: str
    provider: Provider
    environment: BrokerEnvironment
    status: ConnectionStatus
    status_reason: str | None = None
    created_at: datetime | None = None


class OAuthStart(_Dto):
    """Where to send the browser. ``authorization_url`` contains only the
    public client id, redirect URI, scope and the server-side ``state`` nonce."""

    provider: Provider
    authorization_url: str
    expires_at: datetime


class AccountView(_Dto):
    connection_id: str
    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    display_name: str
    broker_name: str | None
    currency: str | None
    supported_markets: tuple[MarketType, ...]
    can_trade: bool
    selectable: bool
    refusal_reason: str | None = None


# -- drafts and start -------------------------------------------------------------


class DraftView(_Dto):
    session_id: str
    version: int
    state: SessionState
    config: SessionConfig
    updated_at: datetime


class DraftEdit(_Dto):
    """Result of editing a draft: the new immutable config plus the explicit
    diff (acceptance test 4). ``risk_changes`` lists risk-related paths."""

    draft: DraftView
    diff: tuple[FieldChange, ...]
    risk_changes: tuple[str, ...]


class StartResult(_Dto):
    session_id: str
    started: bool
    state: SessionState
    preflight: PreflightResult


# -- dashboard ----------------------------------------------------------------------


class BannerKind(StrEnum):
    EXIT_PENDING = "EXIT_PENDING"
    RECONCILING = "RECONCILING"
    BLOCKED = "BLOCKED"
    STOPPING = "STOPPING"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    PROTECTION_FAILURE = "PROTECTION_FAILURE"
    PAUSED_ENTRIES = "PAUSED_ENTRIES"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"  # running in no-trade evidence mode
    RESEARCH_SIMULATION = "RESEARCH_SIMULATION"  # unvalidated hypothesis, simulator only
    STALE_DATA = "STALE_DATA"
    RESIDUAL_EXPOSURE = "RESIDUAL_EXPOSURE"  # crypto dust after flattening
    LOSS_TRIGGER_NOT_CAP = "LOSS_TRIGGER_NOT_CAP"


class Banner(_Dto):
    kind: BannerKind
    level: NotificationLevel
    message: str


class HeaderBadges(_Dto):
    market_type: MarketType
    trading_style: TradingStyle
    provider: Provider
    broker_name: str | None
    mode: Mode
    environment: BrokerEnvironment  # execution environment
    market_status: MarketStatus


class PrimaryMetrics(_Dto):
    """Session economics (allocation basis), never broker-account figures.
    ``stale=True`` means the figures were computed from stale/missing inputs
    and must be rendered as stale (never as a fresh exact value)."""

    session_allocation: Money
    session_equity: Money  # "Balance" tile: session equity, labelled as such
    net_profit: Money
    total_trades: int
    ongoing_trades: int
    wins: int
    losses: int
    fees: Money
    financing: Money
    target_ending_balance: Money
    target_status: TargetStatus
    time_remaining_seconds: int = Field(ge=0)
    realised_pnl: Money | None = None
    unrealised_pnl: Money | None = None  # executable estimate
    estimated_exit_costs: Money | None = None
    settled_fees: Money | None = None
    stale: bool = False
    stale_reasons: tuple[str, ...] = ()
    as_of: datetime | None = None


class ForexRiskPanel(_Dto):
    """Broker-account and exposure figures, shown visually distinct from the
    session allocation/equity (spec section 16, acceptance test 26)."""

    account_currency: str
    broker_balance: Money
    broker_equity: Money | None
    broker_equity_source: FigureSource
    free_margin: Money | None
    free_margin_source: FigureSource
    margin_used: Money | None
    margin_used_source: FigureSource
    notional_exposure: Money
    effective_leverage: StrictDecimal | None
    effective_leverage_cap: StrictDecimal
    spread_pips: dict[str, StrictDecimal]  # canonical symbol -> current spread in pips
    daily_flatten_at: datetime | None
    financing_charged: Money
    as_of: datetime


class PositionRow(_Dto):
    position_id: str
    canonical_symbol: str
    direction: Direction  # UI shows LONG as BUY, SHORT as SELL
    quantity: StrictDecimal  # native units
    lot_equivalent: StrictDecimal | None
    entry_price: StrictDecimal
    executable_close_price: StrictDecimal | None
    stop_loss: StrictDecimal | None
    take_profit: StrictDecimal | None
    net_pnl: Money  # account currency, primary
    pips: StrictDecimal | None
    opened_at: datetime
    holding_seconds: int = Field(ge=0)
    exit_deadline: datetime | None
    status: PositionStatus
    ownership: Ownership
    #: Execution quality of the entry (revision 3.1; None until measured).
    entry_slippage_bps: StrictDecimal | None = None  # signed, + = adverse
    entry_slippage_pips: StrictDecimal | None = None
    entry_latency_ms: int | None = None


class SupportedCombination(_Dto):
    """One (market, style, strategy) the Start flow may offer for the selected
    account (revision 3.1; spec section 3 'only show supported combinations'):
    derived from the registered ResearchSpecs and the account's capabilities."""

    market_type: MarketType
    trading_style: TradingStyle
    strategy_version: str  # "<spec_id>@<version>"
    title: str
    instruments: tuple[str, ...]
    directions: tuple[Direction, ...]
    research_hypothesis: bool = True  # always True in this build
    missing_capabilities: tuple[str, ...] = ()  # non-empty => shown disabled with the reason


class TimingView(_Dto):
    now: datetime
    started_at: datetime | None
    deadline: datetime | None
    time_remaining_seconds: int = Field(ge=0)
    market_status: MarketStatus
    next_entry_window_start: datetime | None
    next_forced_exit: datetime | None
    daily_flatten_at: datetime | None
    entries_blocked_reason: str | None


class NotificationView(_Dto):
    notification_id: str
    level: NotificationLevel
    title: str
    message: str
    created_at: datetime
    session_id: str | None = None
    code: str | None = None


class EquityPoint(_Dto):
    at: datetime
    session_equity: Money
    stale: bool = False


class ScreenState(StrEnum):
    """Which dashboard screen to render (v1.3 section 9)."""

    LOADING = "LOADING"
    DISCONNECTED = "DISCONNECTED"  # backend/broker unreachable; server-side supervision continues
    STALE = "STALE"  # data older than thresholds; figures shown as stale
    EMPTY = "EMPTY"  # no trades yet / no sessions
    BLOCKED = "BLOCKED"  # readiness blockers; each with cause + next action
    EXIT_PENDING = "EXIT_PENDING"  # exposure not yet verified closed
    NORMAL = "NORMAL"
    COMPLETED = "COMPLETED"


class FreshnessView(_Dto):
    as_of: datetime
    newest_quote_received_at: datetime | None
    oldest_input_at: datetime | None
    stale: bool
    stale_reasons: tuple[str, ...] = ()
    clock_status: str  # backend.core.freshness.ClockHealthStatus value


class ControlsView(_Dto):
    """Desired state, kept visually separate from observed broker exposure."""

    started: bool
    entries_paused: bool
    stop_requested: SessionEndReason | None
    stop_requested_at: datetime | None
    emergency: bool
    can_pause: bool
    can_resume: bool
    can_stop: bool
    can_emergency_stop: bool


class ExposureView(_Dto):
    """Observed broker exposure from the last reconciliation."""

    as_of: datetime | None
    stale: bool
    owned_open_positions: int
    executable_entry_orders: int
    unresolved_order_outcomes: int
    unknown_ownership_records: int
    fully_flat: bool  # False whenever anything is unresolved or residual dust remains
    residual_exposure: tuple[str, ...] = ()  # e.g. "0.00000312 BTC ~ 0.21 USDT (below minimum)"


class PerformanceStats(_Dto):
    """Derived from the ledger (``source="ledger"``) for one mode and currency.
    Zero-denominator safety: a rate whose denominator is zero is ``None``."""

    mode: Mode
    currency: str
    source: str = "ledger"
    as_of: datetime
    stale: bool = False
    sample_size: int = Field(ge=0)  # closed trades
    wins: int = Field(ge=0)
    losses: int = Field(ge=0)
    win_rate: StrictDecimal | None = None
    net_expectancy: Money | None = None  # mean net P&L per closed trade
    average_win: Money | None = None
    average_loss: Money | None = None
    profit_factor: StrictDecimal | None = None
    max_drawdown: Money
    max_drawdown_fraction: StrictDecimal | None = None
    net_pnl: Money

    def model_post_init(self, __context: Any) -> None:
        if self.wins + self.losses > self.sample_size:
            raise ValueError("wins + losses cannot exceed sample size")
        if self.sample_size == 0 and (self.win_rate is not None or self.net_expectancy is not None):
            raise ValueError("no closed trades: win rate and expectancy must be None")
        if self.wins == 0 and self.average_win is not None:
            raise ValueError("no wins: average win must be None")
        if self.losses == 0 and (self.average_loss is not None or self.profit_factor is not None):
            raise ValueError("no losses: average loss and profit factor must be None")


class OutcomeView(_Dto):
    outcome: SessionOutcome
    final_equity: Money
    required_ending_equity: Money
    amended: bool
    amendment_notes: tuple[str, ...] = ()
    residual_exposure_disclosure: str | None = None


class RunningChangeView(_Dto):
    """Result of a tightening request on a running session."""

    session_id: str
    applied: bool
    changes: tuple[FieldChange, ...]
    directions: tuple[ChangeDirection, ...]
    refusal: str | None = None
    config_hash: str | None = None


class DashboardState(_Dto):
    session_id: str
    state: SessionState
    screen: ScreenState
    mode: Mode  # shown prominently
    research_simulation: bool  # True only for Mode.RESEARCH_SIMULATION
    controls: ControlsView
    exposure: ExposureView
    header: HeaderBadges
    metrics: PrimaryMetrics
    forex_risk: ForexRiskPanel | None  # None for crypto spot; expandable panel
    positions: tuple[PositionRow, ...]
    timing: TimingView
    readiness: ReadinessPanel
    readiness_flags: ReadinessFlags
    decisions: tuple[DecisionRecord, ...]  # most recent first
    performance: PerformanceStats
    freshness: FreshnessView
    banners: tuple[Banner, ...]
    notifications: tuple[NotificationView, ...]
    equity_series: tuple[EquityPoint, ...]  # same ledger as metrics/performance
    outcome: OutcomeView | None
    as_of: datetime

    def model_post_init(self, __context: Any) -> None:
        if self.research_simulation != (self.mode is Mode.RESEARCH_SIMULATION):
            raise ValueError("research_simulation flag must match the mode")
        if self.performance.mode is not self.mode or self.header.mode is not self.mode:
            raise ValueError("dashboard sections must all carry the session mode")
        if self.state is SessionState.EXIT_PENDING and self.screen is not ScreenState.EXIT_PENDING:
            raise ValueError("EXIT_PENDING sessions must render the EXIT_PENDING screen")
        if self.state is SessionState.COMPLETED and self.outcome is None:
            raise ValueError("a completed session shows its outcome")


# -- sessions list & history ---------------------------------------------------------


class SessionSummary(_Dto):
    session_id: str
    mode: Mode
    environment: BrokerEnvironment
    market_type: MarketType
    trading_style: TradingStyle
    provider: Provider
    account_id: str | None
    state: SessionState
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    stop_reason: SessionEndReason | None
    outcome: SessionOutcome | None
    target_status: TargetStatus | None


class HistoryQuery(_Dto):
    """Performance filters (spec section 16). ``mode`` is **required**."""

    mode: Mode
    market_type: MarketType | None = None
    trading_style: TradingStyle | None = None
    provider: Provider | None = None
    session_id: str | None = None
    instrument: str | None = None
    direction: Direction | None = None
    start: datetime | None = None
    end: datetime | None = None
    limit: int = Field(default=500, ge=1, le=5000)


class HistoryRow(_Dto):
    mode: Mode
    environment: BrokerEnvironment
    provider: Provider
    market_type: MarketType
    trading_style: TradingStyle
    session_id: str
    position_id: str
    canonical_symbol: str
    direction: Direction
    quantity: StrictDecimal
    entry_price: StrictDecimal
    exit_price: StrictDecimal
    opened_at: datetime
    closed_at: datetime
    gross_pnl: Money
    costs: Money
    net_pnl: Money
    confirmed_by_broker: bool


class HistoryTotals(_Dto):
    """Totals for one mode and one account currency (never summed across currencies)."""

    mode: Mode
    currency: str
    trades: int
    wins: int
    losses: int
    net_pnl: Money
    fees: Money
    performance: PerformanceStats | None = None


class HistoryResult(_Dto):

    query: HistoryQuery
    rows: tuple[HistoryRow, ...]
    totals: tuple[HistoryTotals, ...]  # one per currency, all for query.mode
    truncated: bool = False

    def model_post_init(self, __context: Any) -> None:
        for row in self.rows:
            if row.mode is not self.query.mode:
                raise ValueError("history rows must all belong to the queried mode")
        for t in self.totals:
            if t.mode is not self.query.mode:
                raise ValueError("history totals must all belong to the queried mode")

