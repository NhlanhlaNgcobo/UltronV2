"""Session configuration schema (spec section 17) and preflight result types.

``SessionConfig`` validates *structure and invariants* that hold for any draft
(e.g. crypto spot is long-only and unleveraged, null leverage is never
unlimited, the probability gate cannot be lowered below 0.85). It deliberately
allows incomplete drafts (``maximum_session_loss=None``, ``model_version=None``)
because the Start flow edits a draft step by step; **completeness is enforced by
preflight**, which must return a blocker for every missing required item before
Start is allowed (spec section 17: "Preflight must reject Start until all
required risk, strategy, schedule and model settings are supplied and valid").

The preflight *implementation* lives in ``backend/sessions/preflight.py``; this
module only defines its result types so the API and frontend share them.

**Provider, account and mode (spec section 4 steps 2-3; acceptance tests 2, 3).**
``provider`` + ``connection_id`` + ``account_id`` name the *selected account*,
which preflight always requires (``ACCOUNT_NOT_SELECTED``) and whose
``BrokerAccountRef.supported_markets`` must contain ``market_type``
(``ACCOUNT_MARKET_MISMATCH``; this is how "Forex requires a forex broker
account" holds in every mode). ``mode`` decides where orders execute:

* ``PAPER`` - orders always execute on the built-in simulator
  (:meth:`SessionConfig.execution_provider` is ``SIMULATED``). The selected
  account is either a simulated account (provider ``SIMULATED``; the paper
  broker's ``discover_accounts`` lists e.g. ``paper-forex-USD`` and
  ``paper-crypto-USDT``) or a broker DEMO account used read-only for
  instrument specs and quotes. A LIVE account is refused.
* ``BROKER_DEMO`` - orders go to the selected DEMO account.
* ``LIVE`` - disabled in this build.

The environment check uses :func:`backend.core.safety.account_environment_permitted`.

* ``RESEARCH_SIMULATION`` - unvalidated research hypotheses on the simulator
  only (v1.3 sections 3-4); labelled everywhere, never operational evidence.

**Editing drafts.** :meth:`SessionConfig.with_changes` re-validates every
invariant and returns the explicit diff (spec section 17, acceptance test 4).
``SessionConfig.model_copy`` is overridden so ``update=`` cannot skip
validation either.

**Frozen at Start (v1.3 section 6).** The config, ``strategy_version`` and
``model_version`` are frozen when the session starts (:func:`config_hash`
persisted on the session record). While the session runs, only *tightening*
changes are possible, through :func:`classify_running_change`; anything that
loosens risk (or changes identity, target, budget, duration, mode, account,
schedule, strategy or model) is refused and requires ending the session and
starting a new one. Every accepted tightening is audited.

**Product-owner decisions recorded in this schema (docs/AUDIT.md):**

* ``maximum_session_loss`` must be ``<= initial_budget``. It is a **loss
  trigger**, not a guaranteed cap: gaps, slippage beyond the allowance,
  liquidation and broker rules can lose more on a margined account.
* Crypto spot may set ``allow_overnight_positions=true`` (default false);
  forex is always false. **Runtime meaning (revision 3.1):** with ``false``
  (every forex session, and crypto by default) ``schedule`` is required and
  its ``daily_flatten_time`` is the overnight boundary (the daily flatten
  and the entry cutoff before it apply; crypto may use ``market_timezone``
  "UTC"). With ``true`` (crypto spot only) ``schedule`` is optional: the
  timing policy enforces no daily flatten and no flatten cutoff - only the
  deadline, max holding time, market status and, if a schedule is given, its
  entry window. See :meth:`SessionConfig.schedule_required`.
* Slippage allowance is in **bps of price** (``slippage_allowance_bps``);
  the UI shows the pip equivalent per instrument.
* ``maximum_effective_leverage=None`` means a **1x cap** (never unlimited),
  so a 10-unit forex allocation cannot fit a broker minimum: preflight blocks
  with a plain-language explanation; paper/demo users must set an explicit cap.
* Cross-midnight entry windows are rejected (future work).
* ``model_version=None`` is allowed: the session can run (PAPER /
  BROKER_DEMO) but the evidence gate fails closed, so every decision is a
  logged "insufficient evidence" no-trade (preflight WARNING
  ``EVIDENCE_NO_TRADE_MODE``). ``strategy_version`` must name a registered
  ``ResearchSpec``.
"""

from __future__ import annotations

from datetime import datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from backend.core.enums import (
    PROVIDER_MARKETS,
    SessionState,
    Direction,
    MarketStatus,
    MarketType,
    Mode,
    Provider,
    TradingStyle,
)
from backend.core.freshness import DataFreshnessPolicy
from backend.core.money import Money, to_decimal, validate_currency

__all__ = [
    "MIN_VALIDATED_PROBABILITY",
    "UNLEVERAGED",
    "StrictDecimal",
    "RiskSettings",
    "ExecutionPolicy",
    "ScheduleSettings",
    "FilterSettings",
    "SessionConfig",
    "FieldChange",
    "config_diff",
    "RISK_FIELD_PATHS",
    "IDENTITY_FIELD_PATHS",
    "STRATEGY_VERSION_SEPARATOR",
    "parse_strategy_version",
    "ChangeDirection",
    "RunningChange",
    "classify_running_change",
    "config_hash",
    "ReadinessFlags",
    "DRAFT_EDITABLE_STATES",
    "PreflightSeverity",
    "PreflightCode",
    "PreflightIssue",
    "ModelReadiness",
    "PreflightReview",
    "PreflightResult",
]

#: The validated entry-probability gate. Can be raised per session, never lowered.
MIN_VALIDATED_PROBABILITY = Decimal("0.85")
#: Effective-leverage cap used when ``maximum_effective_leverage`` is null.
UNLEVERAGED = Decimal("1")
#: ``strategy_version`` is ``"<spec_id>@<version>"`` (revision 3.1).
STRATEGY_VERSION_SEPARATOR = "@"


def parse_strategy_version(value: str) -> tuple[str, str]:
    """Split ``"<spec_id>@<version>"``; raises ValueError otherwise."""
    spec_id, sep, version = value.partition(STRATEGY_VERSION_SEPARATOR)
    if not sep or not spec_id.strip() or not version.strip() or STRATEGY_VERSION_SEPARATOR in version:
        raise ValueError("strategy_version must be '<spec_id>@<version>'")
    return spec_id, version


def _reject_float(value: Any) -> Any:
    if isinstance(value, float):
        raise ValueError("floats are not accepted for monetary/decimal fields; send a string")
    if isinstance(value, (int, str, Decimal)) and not isinstance(value, bool):
        return to_decimal(value)
    return value


#: Decimal that refuses float input (JSON numbers with fractions must be strings).
StrictDecimal = Annotated[Decimal, BeforeValidator(_reject_float)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", use_enum_values=False)


class RiskSettings(_Frozen):
    """Per-session risk configuration (spec sections 10-11). Amounts are in the
    session's ``account_currency``."""

    max_risk_per_trade: StrictDecimal = Field(gt=0, description="Planned loss at stop, incl. costs")
    slippage_allowance_bps: StrictDecimal = Field(
        ge=0, description="Documented slippage allowance in basis points of price"
    )
    margin_buffer_ratio: StrictDecimal = Field(
        default=Decimal("0.50"),
        ge=0,
        description="Extra free margin required on top of initial margin (0.50 = +50%)",
    )
    max_notional_exposure: StrictDecimal | None = Field(
        default=None, gt=0, description="Optional absolute notional cap (account currency)"
    )
    min_free_margin_ratio_after_entry: StrictDecimal = Field(
        default=Decimal("0.50"),
        ge=0,
        lt=1,
        description=(
            "Account-wide margin headroom (v1.3 section 7): after the entry, broker free margin "
            "must stay >= this fraction of broker equity, because unrelated positions on the "
            "account affect liquidation even though their P&L is excluded from the session"
        ),
    )
    #: Margin-protection exit (revision 3.1; spec section 15): when broker free
    #: margin falls below this fraction of broker equity while session-owned
    #: margined positions are open, the engine issues PROTECTIVE closes
    #: (``ExitReason.MARGIN_PROTECTION``), independent of any probability.
    #: Must be below ``min_free_margin_ratio_after_entry``. Unknown broker
    #: equity/free margin on a margined position also triggers it.
    margin_protection_free_margin_ratio: StrictDecimal = Field(default=Decimal("0.25"), ge=0, lt=1)

    @model_validator(mode="after")
    def _margin_ratios(self) -> "RiskSettings":
        if self.margin_protection_free_margin_ratio >= self.min_free_margin_ratio_after_entry and (
            self.min_free_margin_ratio_after_entry > 0
        ):
            raise ValueError(
                "margin_protection_free_margin_ratio must be below min_free_margin_ratio_after_entry"
            )
        return self


class ExecutionPolicy(_Frozen):
    """Entry throttles, data freshness, retry, reconciliation and lease policy
    (spec sections 7, 8; v1.3 sections 5, 8)."""

    max_holding_minutes: int = Field(gt=0, le=24 * 60)
    cooldown_seconds_after_exit: int = Field(default=60, ge=0)
    max_entries_per_hour: int = Field(default=4, ge=0)
    max_quote_age_ms: int = Field(default=2000, gt=0)
    max_quote_event_age_ms: int = Field(default=3000, gt=0)
    max_conversion_rate_age_ms: int = Field(default=5000, gt=0)
    max_account_snapshot_age_ms: int = Field(default=30_000, gt=0)
    max_clock_offset_ms: int = Field(default=1000, gt=0)
    exit_retry_initial_seconds: int = Field(default=2, gt=0)
    exit_retry_max_seconds: int = Field(default=60, gt=0)
    #: Alert escalation after this many failed exit attempts. Exhausting a
    #: retry budget never abandons an EXIT_PENDING position: retries continue
    #: at ``exit_retry_max_seconds`` and the alert stays CRITICAL.
    exit_retry_alert_after_attempts: int = Field(default=3, gt=0)
    #: Bounded dispatch attempts for an entry. An UNKNOWN outcome is never
    #: retried blindly: it is reconciled first (acceptance test 22).
    max_entry_dispatch_attempts: int = Field(default=1, ge=1, le=3)
    #: Periodic reconciliation interval while RUNNING / PAUSED_ENTRIES (v1.3 section 5).
    reconcile_interval_seconds: int = Field(default=60, gt=0, le=3600)
    #: Time allowed for broker-native protection to be confirmed on a fill.
    protection_verify_timeout_seconds: int = Field(default=5, gt=0, le=120)
    #: Execution-owner lease TTL; renewed every ttl/3.
    lease_ttl_seconds: int = Field(default=15, ge=3, le=300)
    #: An OPEN intent still PERSISTED after this long is abandoned unsent
    #: (pre-dispatch guard, revision 3.1) and its reservation released.
    max_entry_queue_age_seconds: int = Field(default=5, gt=0, le=300)

    @model_validator(mode="after")
    def _retry_order(self) -> "ExecutionPolicy":
        if self.exit_retry_initial_seconds > self.exit_retry_max_seconds:
            raise ValueError("exit_retry_initial_seconds must be <= exit_retry_max_seconds")
        return self

    def freshness_policy(self) -> DataFreshnessPolicy:
        """Session-level thresholds; the engine combines them with the
        strategy's own policy via ``DataFreshnessPolicy.stricter``."""
        return DataFreshnessPolicy(
            max_quote_age_ms=self.max_quote_age_ms,
            max_quote_event_age_ms=self.max_quote_event_age_ms,
            max_conversion_rate_age_ms=self.max_conversion_rate_age_ms,
            max_account_snapshot_age_ms=self.max_account_snapshot_age_ms,
            max_clock_offset_ms=self.max_clock_offset_ms,
        )


class ScheduleSettings(_Frozen):
    """Intraday entry window and daily flattening, in a market timezone (spec section 8).

    Times are wall-clock times in ``market_timezone`` (IANA name), so DST is
    handled by zoneinfo, never by a fixed UTC offset.
    """

    market_timezone: str = Field(description="IANA tz, e.g. America/New_York")
    entry_window_start: time
    entry_window_end: time
    daily_flatten_time: time
    entry_cutoff_minutes_before_flatten: int = Field(default=30, ge=0)
    weekly_close_buffer_minutes: int = Field(default=60, ge=0)

    @field_validator("market_timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _window_order(self) -> "ScheduleSettings":
        """Semantics (v1.1): all three times are on the **same market-local
        calendar day**; cross-midnight entry windows are not supported and are
        rejected. Required: ``start < end <= flatten - cutoff``, so the last
        entry is always at least ``entry_cutoff_minutes_before_flatten`` before
        that day's flatten instant (spec section 8)."""

        def minutes(t: time) -> int:
            if t.tzinfo is not None:
                raise ValueError("schedule times are naive wall-clock times in market_timezone")
            return t.hour * 60 + t.minute + (1 if (t.second or t.microsecond) else 0)

        start = minutes(self.entry_window_start)
        end = minutes(self.entry_window_end)
        flatten = minutes(self.daily_flatten_time)
        if start >= end:
            raise ValueError(
                "entry_window_start must be before entry_window_end (cross-midnight windows unsupported)"
            )
        latest_entry = flatten - self.entry_cutoff_minutes_before_flatten
        if latest_entry < 0:
            raise ValueError("entry cutoff before flatten crosses midnight")
        if end > latest_entry:
            raise ValueError(
                "entry window must end at or before daily_flatten_time minus entry_cutoff_minutes_before_flatten"
            )
        return self


class FilterSettings(_Frozen):
    """Independent spread/volatility filters (spec section 14)."""

    max_spread_pips: StrictDecimal | None = Field(default=None, gt=0, description="Forex")
    max_spread_bps: StrictDecimal | None = Field(default=None, gt=0, description="Crypto spot")
    max_volatility_ratio: StrictDecimal | None = Field(
        default=None, gt=0, description="Short/long realised-volatility ratio ceiling"
    )


class SessionConfig(_Frozen):
    """Session configuration (spec section 17). Immutable once created; editing
    the draft produces a new instance. Never interpreted as executable until
    preflight passes."""

    schema_version: Literal["1.3"] = "1.3"
    market_type: MarketType
    trading_style: TradingStyle
    provider: Provider
    mode: Mode
    connection_id: str | None = None
    account_id: str | None = None
    account_currency: str
    initial_budget: StrictDecimal = Field(gt=0)
    target_net_profit: StrictDecimal = Field(gt=0)
    duration_hours: int = Field(gt=0, le=24 * 31)
    #: Loss *trigger* (<= initial_budget), not a guaranteed cap; see module docstring.
    maximum_session_loss: StrictDecimal | None = None
    minimum_validated_probability: StrictDecimal = MIN_VALIDATED_PROBABILITY
    allowed_instruments: tuple[str, ...] = Field(min_length=1)
    allowed_directions: tuple[Direction, ...] = Field(min_length=1)
    max_concurrent_positions: int = Field(default=1, ge=1, le=20)
    maximum_effective_leverage: StrictDecimal | None = None
    allow_overnight_positions: bool = False
    calendar_policy_id: str | None = None
    strategy_version: str | None = None
    model_version: str | None = None
    risk: RiskSettings | None = None
    execution: ExecutionPolicy | None = None
    schedule: ScheduleSettings | None = None
    filters: FilterSettings | None = None

    # field validators ----------------------------------------------------
    @field_validator("strategy_version")
    @classmethod
    def _strategy_version(cls, v: str | None) -> str | None:
        if v is not None:
            parse_strategy_version(v)
        return v

    @field_validator("account_currency")
    @classmethod
    def _ccy(cls, v: str) -> str:
        return validate_currency(v)

    @field_validator("allowed_instruments")
    @classmethod
    def _instruments(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(s.strip().upper() for s in v)
        if any(not s for s in cleaned):
            raise ValueError("instrument names must be non-empty")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("duplicate instruments")
        return cleaned

    @field_validator("allowed_directions")
    @classmethod
    def _directions(cls, v: tuple[Direction, ...]) -> tuple[Direction, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate directions")
        return v

    @field_validator("minimum_validated_probability")
    @classmethod
    def _probability(cls, v: Decimal) -> Decimal:
        if v < MIN_VALIDATED_PROBABILITY or v > 1:
            raise ValueError("minimum_validated_probability must be within [0.85, 1]; it may not be lowered")
        return v

    @field_validator("maximum_effective_leverage")
    @classmethod
    def _leverage(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and v <= 0:
            raise ValueError("maximum_effective_leverage must be > 0 (null means unleveraged, not unlimited)")
        return v

    # cross-field invariants ----------------------------------------------
    @model_validator(mode="after")
    def _invariants(self) -> "SessionConfig":
        if self.market_type not in PROVIDER_MARKETS[self.provider]:
            raise ValueError(f"provider {self.provider} does not serve market {self.market_type}")
        if self.mode not in (Mode.PAPER, Mode.RESEARCH_SIMULATION) and self.provider is Provider.SIMULATED:
            raise ValueError("SIMULATED provider is only valid in PAPER / RESEARCH_SIMULATION mode")
        if self.market_type is MarketType.CRYPTO_SPOT:
            if set(self.allowed_directions) != {Direction.LONG}:
                raise ValueError("crypto spot is long-only")
            if self.maximum_effective_leverage not in (None, UNLEVERAGED):
                raise ValueError("crypto spot is unleveraged")
        if self.market_type is MarketType.FOREX and self.allow_overnight_positions:
            # Spec section 2: "No overnight positions" applies to forex scalping and day trading.
            raise ValueError("overnight positions are not allowed for forex scalping/day trading")
        if self.maximum_session_loss is not None:
            if self.maximum_session_loss <= 0:
                raise ValueError("maximum_session_loss must be > 0")
            if self.maximum_session_loss > self.initial_budget:
                raise ValueError("maximum_session_loss may not exceed the session allocation")
        if self.risk is not None and self.maximum_session_loss is not None:
            if self.risk.max_risk_per_trade > self.maximum_session_loss:
                raise ValueError("max_risk_per_trade may not exceed maximum_session_loss")
        return self

    # derived values --------------------------------------------------------
    def required_ending_equity(self) -> Money:
        """Allocation + NET profit target, frozen in the account currency
        (spec section 1: 10.00 + 100.00 = 110.00)."""
        return Money(self.initial_budget + self.target_net_profit, self.account_currency)

    def execution_provider(self) -> Provider:
        """Where orders execute: always the simulator in PAPER and
        RESEARCH_SIMULATION (see module docstring)."""
        return Provider.SIMULATED if self.mode in (Mode.PAPER, Mode.RESEARCH_SIMULATION) else self.provider

    @property
    def is_research_simulation(self) -> bool:
        return self.mode is Mode.RESEARCH_SIMULATION

    def schedule_required(self) -> bool:
        """``schedule`` is required unless crypto spot opted into overnight
        holding (module docstring); preflight blocks ``SCHEDULE_MISSING``
        exactly when this is True and ``schedule`` is None."""
        return not (self.market_type is MarketType.CRYPTO_SPOT and self.allow_overnight_positions)

    def daily_flatten_enforced(self) -> bool:
        """Whether the timing policy applies the daily flatten and its entry cutoff."""
        return self.schedule_required()

    def with_changes(self, **changes: Any) -> tuple["SessionConfig", tuple["FieldChange", ...]]:
        """Return a **re-validated** new draft plus the explicit diff.

        Only the named fields change; e.g. changing ``trading_style`` never
        touches risk fields (acceptance test 4). Nested settings may be given
        as model instances or dicts and are validated in full.
        """
        data: dict[str, Any] = self.model_dump()
        for key, value in changes.items():
            if key not in type(self).model_fields:
                raise ValueError(f"unknown SessionConfig field {key!r}")
            data[key] = value.model_dump() if isinstance(value, BaseModel) else value
        new = type(self).model_validate(data)
        return new, config_diff(self, new)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> "SessionConfig":
        """Overridden: ``update`` goes through :meth:`with_changes` so invariants
        (crypto long-only/unleveraged, forex no-overnight, ...) cannot be bypassed."""
        if update:
            return self.with_changes(**dict(update))[0]
        return super().model_copy(deep=deep)

    def effective_leverage_cap(self) -> Decimal:
        """Maximum effective leverage the engine may use. ``None`` -> 1 (unleveraged).

        Never unlimited and never derived from the broker's offered leverage.
        """
        return self.maximum_effective_leverage if self.maximum_effective_leverage is not None else UNLEVERAGED


class FieldChange(_Frozen):
    """One changed field between two drafts; ``path`` is dotted for nested
    settings (e.g. ``risk.max_risk_per_trade``). Values are JSON-mode."""

    path: str
    old: Any = None
    new: Any = None
    risk_related: bool = False
    #: Mode / provider / account / strategy / model change (highlighted on Review).
    identity_related: bool = False


#: Dotted paths (or prefixes ending in ".") the UI must highlight as risk
#: changes in an edit diff.
RISK_FIELD_PATHS: frozenset[str] = frozenset(
    {
        "initial_budget",
        "target_net_profit",
        "duration_hours",
        "maximum_session_loss",
        "max_concurrent_positions",
        "maximum_effective_leverage",
        "allow_overnight_positions",
        "minimum_validated_probability",
        "allowed_directions",
        "risk.",
        "execution.",
        "schedule.",
        "filters.",
        "allowed_instruments",
        "calendar_policy_id",
    }
)

#: Identity fields: never risk-neutral, always highlighted on Review.
IDENTITY_FIELD_PATHS: frozenset[str] = frozenset(
    {"mode", "provider", "connection_id", "account_id", "account_currency", "market_type",
     "trading_style", "strategy_version", "model_version"}
)


def _is_risk_path(path: str) -> bool:
    return any(path == r or (r.endswith(".") and (path.startswith(r) or path == r[:-1])) for r in RISK_FIELD_PATHS)


def _flatten(prefix: str, value: Any, out: dict[str, Any]) -> None:
    if isinstance(value, dict) and value:
        for k, v in value.items():
            _flatten(f"{prefix}{k}.", v, out)
    else:
        out[prefix[:-1]] = value


def config_diff(old: "SessionConfig", new: "SessionConfig") -> tuple[FieldChange, ...]:
    """Explicit field-level diff between two drafts (JSON-mode values)."""
    a: dict[str, Any] = {}
    b: dict[str, Any] = {}
    _flatten("", old.model_dump(mode="json"), a)
    _flatten("", new.model_dump(mode="json"), b)
    changes = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) != b.get(path):
            changes.append(
                FieldChange(path=path, old=a.get(path), new=b.get(path), risk_related=_is_risk_path(path),
                            identity_related=path in IDENTITY_FIELD_PATHS)
            )
    return tuple(changes)


# --------------------------------------------------------------------------
# Preflight result types
# --------------------------------------------------------------------------


class PreflightSeverity(StrEnum):
    BLOCKER = "BLOCKER"  # Start is refused
    WARNING = "WARNING"  # shown in review, user must acknowledge
    INFO = "INFO"


class PreflightCode(StrEnum):
    """Stable machine codes for preflight findings. Packages may request additions."""

    LIVE_DISABLED = "LIVE_DISABLED"
    CONFIG_INCOMPLETE = "CONFIG_INCOMPLETE"
    MAX_SESSION_LOSS_MISSING = "MAX_SESSION_LOSS_MISSING"
    RISK_SETTINGS_MISSING = "RISK_SETTINGS_MISSING"
    EXECUTION_POLICY_MISSING = "EXECUTION_POLICY_MISSING"
    SCHEDULE_MISSING = "SCHEDULE_MISSING"
    PROVIDER_MARKET_MISMATCH = "PROVIDER_MARKET_MISMATCH"
    ACCOUNT_NOT_SELECTED = "ACCOUNT_NOT_SELECTED"
    ACCOUNT_MARKET_MISMATCH = "ACCOUNT_MARKET_MISMATCH"  # e.g. crypto account for a forex session
    ACCOUNT_ENVIRONMENT_MISMATCH = "ACCOUNT_ENVIRONMENT_MISMATCH"
    ACCOUNT_CURRENCY_MISMATCH = "ACCOUNT_CURRENCY_MISMATCH"
    ACCOUNT_NOT_TRADABLE = "ACCOUNT_NOT_TRADABLE"
    BROKER_UNAVAILABLE = "BROKER_UNAVAILABLE"
    BROKER_REAUTH_REQUIRED = "BROKER_REAUTH_REQUIRED"
    CAPABILITY_MISSING = "CAPABILITY_MISSING"
    INSTRUMENT_CAPABILITY_MISSING = "INSTRUMENT_CAPABILITY_MISSING"
    GUARANTEED_STOP_REQUIRED = "GUARANTEED_STOP_REQUIRED"
    MARGIN_UNKNOWN = "MARGIN_UNKNOWN"
    NETTING_CONFLICT = "NETTING_CONFLICT"  # non-session position on a NETTING-account instrument
    SCHEDULE_UNMAPPABLE = "SCHEDULE_UNMAPPABLE"
    INSTRUMENT_UNRESOLVED = "INSTRUMENT_UNRESOLVED"
    INSTRUMENT_NOT_TRADABLE = "INSTRUMENT_NOT_TRADABLE"
    DIRECTION_NOT_SUPPORTED = "DIRECTION_NOT_SUPPORTED"
    STRATEGY_MISSING = "STRATEGY_MISSING"
    MODEL_NOT_VALIDATED = "MODEL_NOT_VALIDATED"
    MODEL_MARKET_MISMATCH = "MODEL_MARKET_MISMATCH"
    #: WARNING: no approved validation in scope; the session can run but every
    #: entry decision is an "insufficient evidence" no-trade (v1.3 section 3).
    EVIDENCE_NO_TRADE_MODE = "EVIDENCE_NO_TRADE_MODE"
    #: INFO/WARNING: RESEARCH_SIMULATION - unvalidated hypothesis on the simulator only.
    RESEARCH_SIMULATION_ONLY = "RESEARCH_SIMULATION_ONLY"
    STRATEGY_SPEC_UNKNOWN = "STRATEGY_SPEC_UNKNOWN"  # strategy_version is not a registered ResearchSpec
    ACCOUNT_IN_USE = "ACCOUNT_IN_USE"  # another session holds this execution account
    CLOCK_UNHEALTHY = "CLOCK_UNHEALTHY"
    QUOTE_STALE = "QUOTE_STALE"
    ACCOUNT_MARGIN_HEADROOM = "ACCOUNT_MARGIN_HEADROOM"
    LOSS_TRIGGER_NOT_CAP = "LOSS_TRIGGER_NOT_CAP"  # WARNING: max loss is a trigger, not a cap
    CALENDAR_REQUIRED_UNAVAILABLE = "CALENDAR_REQUIRED_UNAVAILABLE"
    MARKET_CLOSED = "MARKET_CLOSED"
    NO_ENTRY_WINDOW_BEFORE_DEADLINE = "NO_ENTRY_WINDOW_BEFORE_DEADLINE"
    BELOW_MINIMUM_VOLUME = "BELOW_MINIMUM_VOLUME"
    INSUFFICIENT_MARGIN = "INSUFFICIENT_MARGIN"
    LEVERAGE_CAP_EXCEEDED = "LEVERAGE_CAP_EXCEEDED"
    STOP_DISTANCE_RULE = "STOP_DISTANCE_RULE"
    COSTS_EXCEED_EDGE = "COSTS_EXCEED_EDGE"
    CONVERSION_UNAVAILABLE = "CONVERSION_UNAVAILABLE"
    UNRESOLVED_OWNERSHIP = "UNRESOLVED_OWNERSHIP"
    SESSION_ALREADY_RUNNING = "SESSION_ALREADY_RUNNING"
    DEMO_MODE_SUGGESTED = "DEMO_MODE_SUGGESTED"
    #: BLOCKER (revision 3.1): a forex session without ``filters.max_spread_pips``
    #: (or crypto without ``max_spread_bps``) would trade with no spread filter.
    SPREAD_FILTER_MISSING = "SPREAD_FILTER_MISSING"
    #: BLOCKER: BROKER_DEMO on a connection granted only the view ("accounts") scope.
    TRADING_SCOPE_MISSING = "TRADING_SCOPE_MISSING"
    #: BLOCKER: the instrument history needed by the strategy's lookbacks cannot be warmed up.
    HISTORY_UNAVAILABLE = "HISTORY_UNAVAILABLE"
    LOSS_NOT_BOUNDED_WARNING = "LOSS_NOT_BOUNDED_WARNING"


class PreflightIssue(_Frozen):
    """One finding. ``message`` is the plain-language cause and
    ``next_action`` what the user can do (v1.3 section 9)."""

    code: PreflightCode
    severity: PreflightSeverity
    message: str
    next_action: str | None = None
    instrument: str | None = None
    details: dict[str, str] = Field(default_factory=dict)


class ModelReadiness(StrEnum):
    VALIDATED = "VALIDATED"
    NOT_VALIDATED = "NOT_VALIDATED"  # default in this build: no approved ModelValidationRecord
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"  # record exists but its lower bound/sample fails
    EXPIRED = "EXPIRED"
    MISMATCHED = "MISMATCHED"  # e.g. crypto model offered for forex
    RESEARCH_ONLY = "RESEARCH_ONLY"  # RESEARCH_SIMULATION: hypothesis, no validation claimed
    UNKNOWN = "UNKNOWN"


class ReadinessFlags(_Frozen):
    """Three **separate** flags (v1.3 section 8). They are never combined into
    one "ready" boolean, and none implies another.

    * ``operational_ready`` - software, connection, data, schedule, risk and
      reconciliation checks pass for this session right now.
    * ``model_valid`` - an approved, unexpired ``ModelValidationRecord`` covers
      exactly this market/style/broker/instrument/direction scope.
    * ``live_permitted`` - always False in this build (Live hard-disabled).
    """

    operational_ready: bool
    operational_blockers: tuple[str, ...] = ()
    model_valid: bool
    model_validation_ref: str | None = None
    live_permitted: bool = False

    def model_post_init(self, __context: Any) -> None:
        if self.live_permitted:
            raise ValueError("live_permitted is always False in this build")
        if self.operational_ready and self.operational_blockers:
            raise ValueError("operational_ready cannot have blockers")


class PreflightReview(_Frozen):
    """Values shown on the Review step (spec section 4 step 6). Amounts are in
    the account currency unless a field name says otherwise."""

    account_currency: str
    session_allocation: Money
    target_net_profit: Money
    target_ending_equity: Money
    maximum_session_loss: Money | None
    maximum_exposure: Money | None = None
    effective_leverage_cap: StrictDecimal
    estimated_round_trip_costs: Money | None = None
    model_readiness: ModelReadiness = ModelReadiness.NOT_VALIDATED
    market_status: MarketStatus = MarketStatus.UNKNOWN
    next_market_open: datetime | None = None
    next_market_close: datetime | None = None
    daily_flatten_cutoff: datetime | None = None
    margin_required_minimum_trade: Money | None = None
    broker_equity: Money | None = None
    broker_free_margin: Money | None = None
    session_deadline: datetime | None = None
    readiness: ReadinessFlags | None = None
    #: True when Start would run in "insufficient-evidence no-trade mode"
    #: (no approved in-scope record): every decision is logged as a no-trade.
    evidence_no_trade_mode: bool = True
    evidence_mode_note: str = (
        "No approved validation evidence covers this strategy: the session will run, "
        "but every entry decision will be an 'insufficient evidence' no-trade."
    )
    #: Plain-language statement shown on Review: the loss limit is a trigger.
    loss_limit_note: str = (
        "Maximum session loss is a stop trigger, not a guaranteed cap: gaps, slippage, "
        "liquidation and broker rules can cause larger losses."
    )


class PreflightResult(_Frozen):
    """Outcome of preflight. ``passed`` is True only when there are no blockers."""

    evaluated_at: datetime
    issues: tuple[PreflightIssue, ...] = ()
    review: PreflightReview | None = None

    @property
    def blockers(self) -> tuple[PreflightIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreflightSeverity.BLOCKER)

    @property
    def passed(self) -> bool:
        return not self.blockers and self.review is not None


# --------------------------------------------------------------------------
# Running-session changes (v1.3 section 6: tighten allowed + audited,
# loosening requires a new session)
# --------------------------------------------------------------------------


class ChangeDirection(StrEnum):
    TIGHTENING = "TIGHTENING"
    LOOSENING = "LOOSENING"
    FORBIDDEN = "FORBIDDEN"  # identity/target/schedule/strategy fields never change while running


class RunningChange(_Frozen):
    """Result of :func:`classify_running_change`. ``allowed`` only when every
    change is TIGHTENING; the engine then persists the new config with an
    audit event per change (``AuditCategory.CONFIG``, action ``TIGHTEN``)."""

    allowed: bool
    changes: tuple[FieldChange, ...]
    directions: tuple[ChangeDirection, ...]
    refusal: str | None = None


#: Fields where a *smaller* value is tighter (None = no limit = loosest).
_SMALLER_IS_TIGHTER: frozenset[str] = frozenset(
    {
        "maximum_session_loss",
        "max_concurrent_positions",
        "maximum_effective_leverage",
        "risk.max_risk_per_trade",
        "risk.max_notional_exposure",
        "execution.max_holding_minutes",
        "execution.max_entries_per_hour",
        "execution.max_quote_age_ms",
        "execution.max_quote_event_age_ms",
        "execution.max_conversion_rate_age_ms",
        "execution.max_account_snapshot_age_ms",
        "execution.max_clock_offset_ms",
        "execution.reconcile_interval_seconds",
        "execution.max_entry_queue_age_seconds",
        "filters.max_spread_pips",
        "filters.max_spread_bps",
        "filters.max_volatility_ratio",
    }
)
#: Fields where a *larger* value is tighter.
_LARGER_IS_TIGHTER: frozenset[str] = frozenset(
    {
        "minimum_validated_probability",
        "risk.slippage_allowance_bps",
        "risk.margin_buffer_ratio",
        "risk.min_free_margin_ratio_after_entry",
        "risk.margin_protection_free_margin_ratio",
        "execution.cooldown_seconds_after_exit",
    }
)
#: Set-valued fields where a subset is tighter.
_SUBSET_IS_TIGHTER: frozenset[str] = frozenset({"allowed_instruments", "allowed_directions"})
#: ``True -> False`` is tighter.
_FALSE_IS_TIGHTER: frozenset[str] = frozenset({"allow_overnight_positions"})
#: Fields whose None means "no limit" (loosest) rather than "unleveraged".
_NONE_IS_UNLIMITED: frozenset[str] = frozenset(
    {"risk.max_notional_exposure", "filters.max_spread_pips", "filters.max_spread_bps", "filters.max_volatility_ratio"}
)


def _num(v: Any) -> Decimal:
    return to_decimal(v) if not isinstance(v, Decimal) else v


def _direction_of(change: FieldChange) -> ChangeDirection:
    path, old, new = change.path, change.old, change.new
    if path in _SUBSET_IS_TIGHTER:
        o, n = set(old or ()), set(new or ())
        return ChangeDirection.TIGHTENING if n and n < o else ChangeDirection.LOOSENING
    if path in _FALSE_IS_TIGHTER:
        return ChangeDirection.TIGHTENING if old is True and new is False else ChangeDirection.LOOSENING
    if path == "maximum_effective_leverage":
        o = _num(old) if old is not None else UNLEVERAGED
        n = _num(new) if new is not None else UNLEVERAGED
        return ChangeDirection.TIGHTENING if n < o else ChangeDirection.LOOSENING
    if path in _SMALLER_IS_TIGHTER:
        if new is None:
            return ChangeDirection.LOOSENING  # removing a limit
        if old is None:
            return ChangeDirection.TIGHTENING if path in _NONE_IS_UNLIMITED else ChangeDirection.LOOSENING
        return ChangeDirection.TIGHTENING if _num(new) < _num(old) else ChangeDirection.LOOSENING
    if path in _LARGER_IS_TIGHTER:
        if old is None or new is None:
            return ChangeDirection.LOOSENING
        return ChangeDirection.TIGHTENING if _num(new) > _num(old) else ChangeDirection.LOOSENING
    return ChangeDirection.FORBIDDEN


def classify_running_change(old: "SessionConfig", new: "SessionConfig") -> RunningChange:
    """Classify a proposed change to a **running** session's frozen config.

    Allowed only if every changed field is a TIGHTENING. Identity, budget,
    target, duration, mode/provider/account, schedule, calendar policy,
    strategy and model versions are FORBIDDEN (end the session and start a
    new one). The engine still re-runs risk checks after a tightening."""
    changes = config_diff(old, new)
    if not changes:
        return RunningChange(allowed=False, changes=(), directions=(), refusal="no changes")
    directions = tuple(_direction_of(c) for c in changes)
    bad = [c.path for c, d in zip(changes, directions) if d is not ChangeDirection.TIGHTENING]
    if bad:
        return RunningChange(
            allowed=False,
            changes=changes,
            directions=directions,
            refusal="only tightening is allowed while running; end the session to change: " + ", ".join(bad),
        )
    return RunningChange(allowed=True, changes=changes, directions=directions)


def config_hash(config: "SessionConfig") -> str:
    """Stable SHA-256 of the canonical JSON config (persisted at Start and on
    every audited tightening; also used for simulation reproducibility)."""
    import hashlib
    import json

    canonical = json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: Lifecycle states in which the config is editable as a draft (BLOCKED only
#: while the session has not started; the engine checks SessionControls.started).
DRAFT_EDITABLE_STATES: frozenset[SessionState] = frozenset(
    {SessionState.DRAFT, SessionState.READY, SessionState.BLOCKED}
)
