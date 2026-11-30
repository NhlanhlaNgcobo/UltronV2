"""Model validation records, registry and the operational **evidence gate**
(v1.3 section 3; spec section 15; acceptance tests 23, 24; v1.3 scenarios
S10, S11).

Entry rule for operational modes (PAPER, BROKER_DEMO; LIVE is disabled)::

    calibrated probability >= max(0.85, session threshold, record's traded region)
    AND an APPROVED, unexpired ModelValidationRecord whose scope covers
        market, style, provider, broker_name, strategy, model, instrument, direction
    AND the record was produced for exactly the registered ResearchSpec
        (research_spec_hash == spec.content_hash(), label_definition ==
        spec.success_event)
    AND positive estimated net expected value after costs (NetExpectedValue,
        in account-currency Money - see below)
    AND every risk/execution gate (combined separately with combine_gates)

**Expected value (revision 3.1).** The decision pipeline (WP-D) builds one
:class:`NetExpectedValue` per candidate entry, in the **account currency**,
for the sized quantity::

    gross_edge = p * E[win | success] - (1 - p) * E[loss | not success, incl. timeouts]
    net        = gross_edge - live round-trip cost estimate

* ``p`` is the calibrated probability of the signal;
* ``E[win]`` / ``E[loss]`` come from the record's **out-of-sample outcome
  distribution** (``oos_avg_win_gross_r`` / ``oos_avg_loss_gross_r``, price
  outcomes *before* trading costs, timeouts included on the loss side) times
  the sized planned loss at the stop (1R in money) - never the strategy's own
  binary TP/SL payoff (:meth:`NetExpectedValue.from_record`);
* the round-trip cost is the sizer's live estimate (``SizingDecision``):
  commission on both sides incl. per-fill minimum, current spread, slippage
  allowance and conversion fees.

``net <= 0`` blocks: ``COSTS_EXCEED_EDGE`` when the gross edge is positive
but costs consume it, ``NEGATIVE_EXPECTED_VALUE`` otherwise. A missing
estimate fails closed. ``net`` is recorded in
``DecisionRecord.expected_net_outcome`` and the cost in
``DecisionRecord.cost_estimate``.

With no approved record the gate **fails closed** (``INSUFFICIENT_EVIDENCE``),
so in this build no strategy can enter operationally; PAPER / BROKER_DEMO
sessions still run and log "insufficient evidence" no-trade decisions.

``RESEARCH_SIMULATION`` (simulator only, labelled everywhere) replaces the
evidence requirement with the research hypothesis predicate: the gate
returns ``allowed=True`` with code ``RESEARCH_UNVALIDATED``. Its results
never become validation evidence for the same holdout and never unlock
operational modes.

:func:`validation_problems` is the shared structural check that every
validation pipeline (milestone 6, stubbed in this pass) must pass before a
record may be APPROVED. A record with *any* problem never unlocks entries,
whatever its ``status`` field says.

Separation of flags (v1.3 section 8): this module decides **model validity**
only; operational readiness and live permission are separate
(``backend.config.schema.ReadinessFlags``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

from backend.config.schema import MIN_VALIDATED_PROBABILITY
from backend.core.enums import Direction, MarketType, Mode, Provider, TradingStyle
from backend.core.gates import GateDecision
from backend.core.money import Money, to_decimal
from backend.strategies.base import EntrySignal, ProbabilitySource, ResearchSpec, StrategyKey

__all__ = [
    "ValidationStatus",
    "Period",
    "DataSplits",
    "DatasetIdentity",
    "CalibrationEvidence",
    "LowerBoundMethod",
    "LowerBoundPolicy",
    "EffectiveSamplePolicy",
    "StressCase",
    "ValidationScope",
    "ModelValidationRecord",
    "NetExpectedValue",
    "validation_problems",
    "ModelRegistry",
    "NoValidatedModels",
    "evidence_gate",
    "model_valid",
    "EVIDENCE_GATE",
]

EVIDENCE_GATE = "evidence"


class ValidationStatus(StrEnum):
    CANDIDATE = "CANDIDATE"  # produced by (re)training; never auto-replaces an approved model
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    FAILED = "FAILED"
    APPROVED = "APPROVED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"  # e.g. calibration drift / cost change flagged by monitoring


@dataclass(frozen=True, slots=True, kw_only=True)
class Period:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("period end must be after start")

    def overlaps(self, other: "Period") -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True, slots=True, kw_only=True)
class DataSplits:
    """Chronological, disjoint splits (v1.3 section 2). ``embargo`` is the gap
    required between consecutive splits; it must be at least the label
    horizon (purging overlapping labels) and the longest feature lookback.
    Walk-forward folds live inside ``train``; ``test`` is the untouched
    final holdout."""

    train: Period
    calibration: Period
    test: Period
    embargo: timedelta
    label_horizon: timedelta
    max_feature_lookback: timedelta
    walk_forward_folds: int
    test_evaluated_at: datetime  # when the holdout was first evaluated


@dataclass(frozen=True, slots=True, kw_only=True)
class DatasetIdentity:
    dataset_id: str
    source: str
    licence: str
    first_timestamp: datetime
    last_timestamp: datetime
    resolution: str  # e.g. "tick", "1s", "M1"
    bid_ask: bool  # False = mid/trade prices only
    candle_only: bool  # True = OHLC approximation (labelled; insufficient for scalping readiness)
    feature_definitions: tuple[str, ...]
    code_revision: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CalibrationEvidence:
    method: str  # e.g. "isotonic", "platt"
    reliability_plot_ref: str
    brier_score: Decimal
    log_loss: Decimal


class LowerBoundMethod(StrEnum):
    BLOCK_BOOTSTRAP = "BLOCK_BOOTSTRAP"  # dependence-aware
    STATIONARY_BOOTSTRAP = "STATIONARY_BOOTSTRAP"
    WILSON_ON_EFFECTIVE_N = "WILSON_ON_EFFECTIVE_N"
    CLOPPER_PEARSON_ON_EFFECTIVE_N = "CLOPPER_PEARSON_ON_EFFECTIVE_N"


@dataclass(frozen=True, slots=True, kw_only=True)
class LowerBoundPolicy:
    """One-sided lower confidence bound policy for the traded confidence
    region, declared **before** the holdout is evaluated."""

    confidence_level: Decimal  # e.g. 0.95
    method: LowerBoundMethod
    block_length: timedelta | None
    justification: str
    declared_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class EffectiveSamplePolicy:
    """Minimum independent/effective sample policy, declared and justified
    before evaluation (no universal sample count is assumed)."""

    min_effective_samples: int
    min_independent_time_blocks: int
    block_definition: str  # e.g. "one trading day per block"
    justification: str
    declared_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class StressCase:
    """Configurable stress (higher spread, commission, latency, slippage) with
    pass criteria defined before running."""

    name: str
    spread_multiplier: Decimal
    commission_multiplier: Decimal
    extra_latency_ms: int
    extra_slippage_bps: Decimal
    pass_criteria: str
    criteria_declared_at: datetime
    net_expectancy: Decimal | None
    passed: bool | None  # None = not run


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidationScope:
    """Approved scope. Crypto evidence never covers forex (acceptance test 23)."""

    market_type: MarketType
    trading_style: TradingStyle
    provider: Provider
    broker_name: str | None  # cTrader broker (e.g. the demo broker) the costs were measured on
    instruments: frozenset[str]
    directions: frozenset[Direction]


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelValidationRecord:
    """Evidence for one approved model (v1.3 section 3: every listed field)."""

    record_id: str
    key: StrategyKey
    research_spec_id: str
    research_spec_hash: str
    scope: ValidationScope
    dataset: DatasetIdentity
    splits: DataSplits
    label_definition: str  # must equal the ResearchSpec.success_event
    cost_definition: str
    calibration: CalibrationEvidence
    eligible_predictions: int
    executed_trades: int
    independent_time_blocks: int
    effective_sample_size: Decimal
    traded_region_min_probability: Decimal  # lower edge of the confidence region actually traded
    observed_success_rate: Decimal
    success_lower_bound: Decimal
    lower_bound_policy: LowerBoundPolicy
    effective_sample_policy: EffectiveSamplePolicy
    oos_net_expectancy_r: Decimal  # out-of-sample, after costs, full outcome distribution
    #: Out-of-sample outcome distribution used for EV (revision 3.1): mean price
    #: outcome of successful trades and mean loss magnitude of unsuccessful ones
    #: (incl. timeouts and variable loss severity), in R, **before** trading
    #: costs, so live costs are subtracted exactly once.
    oos_avg_win_gross_r: Decimal
    oos_avg_loss_gross_r: Decimal  # positive magnitude
    #: Net-positive outcome probability, reported separately from the success
    #: event (v1.3 section 2).
    observed_net_positive_rate: Decimal
    oos_max_drawdown_r: Decimal
    oos_profit_factor: Decimal | None
    oos_turnover: Decimal
    oos_exposure_fraction: Decimal
    fee_assumptions: str
    spread_assumptions: str
    slippage_assumptions: str
    rejected_orders: int
    timeout_outcomes: int
    stress_cases: tuple[StressCase, ...]
    trials_recorded: int  # every trial/parameter search, so selection bias is visible
    trial_registry_ref: str
    holdout_reused_for_selection: bool
    leakage_checks_passed: bool  # features use only data available at decision time
    status: ValidationStatus
    created_at: datetime
    approved_at: datetime | None
    approved_by: str | None
    expires_at: datetime | None
    review_rules: tuple[str, ...]

    def __post_init__(self) -> None:
        for name in (
            "effective_sample_size", "traded_region_min_probability", "observed_success_rate",
            "success_lower_bound", "oos_net_expectancy_r", "oos_max_drawdown_r", "oos_turnover",
            "oos_exposure_fraction", "oos_avg_win_gross_r", "oos_avg_loss_gross_r",
            "observed_net_positive_rate",
        ):
            object.__setattr__(self, name, to_decimal(getattr(self, name)))
        if self.oos_avg_loss_gross_r < 0 or self.oos_avg_win_gross_r < 0:
            raise ValueError("outcome magnitudes are non-negative (loss is a magnitude)")
        if not (0 <= self.observed_net_positive_rate <= 1):
            raise ValueError("observed_net_positive_rate must be within [0, 1]")


@dataclass(frozen=True, slots=True, kw_only=True)
class NetExpectedValue:
    """Per-entry EV estimate in the **account currency** (module docstring).
    ``expected_loss`` is a positive magnitude. Built by the decision pipeline
    from the record's outcome distribution and the sizer's live cost estimate."""

    probability: Decimal
    expected_win: Money
    expected_loss: Money
    round_trip_cost: Money

    def __post_init__(self) -> None:
        object.__setattr__(self, "probability", to_decimal(self.probability))
        if not (0 <= self.probability <= 1):
            raise ValueError("probability must be within [0, 1]")
        currencies = {self.expected_win.currency, self.expected_loss.currency, self.round_trip_cost.currency}
        if len(currencies) != 1:
            raise ValueError("EV components must share the account currency")
        if self.expected_loss.is_negative() or self.expected_win.is_negative() or self.round_trip_cost.is_negative():
            raise ValueError("EV components are non-negative magnitudes")

    @classmethod
    def from_record(
        cls, record: "ModelValidationRecord", *, probability: Decimal, one_r: Money, round_trip_cost: Money
    ) -> "NetExpectedValue":
        """Standard construction: 1R = the sized planned loss at the stop."""
        return cls(
            probability=probability,
            expected_win=Money(one_r.amount * record.oos_avg_win_gross_r, one_r.currency),
            expected_loss=Money(one_r.amount * record.oos_avg_loss_gross_r, one_r.currency),
            round_trip_cost=round_trip_cost,
        )

    @property
    def gross_edge(self) -> Money:
        p = self.probability
        return Money(p * self.expected_win.amount - (1 - p) * self.expected_loss.amount, self.expected_win.currency)

    @property
    def net(self) -> Money:
        return self.gross_edge - self.round_trip_cost


def validation_problems(record: ModelValidationRecord, now: datetime) -> tuple[str, ...]:
    """Structural evidence problems (empty = the record *may* be approved).

    Codes: SPLIT_OVERLAP, SPLIT_ORDER, EMBARGO_TOO_SHORT, HOLDOUT_REUSED,
    FEATURE_LEAKAGE, POLICY_DECLARED_AFTER_HOLDOUT, LOWER_BOUND_BELOW_THRESHOLD,
    LOWER_BOUND_ABOVE_OBSERVED, INSUFFICIENT_EFFECTIVE_SAMPLE,
    INSUFFICIENT_TIME_BLOCKS, NON_POSITIVE_EXPECTANCY, STRESS_NOT_RUN,
    STRESS_FAILED, CANDLE_ONLY_SCALPING, TRIALS_NOT_RECORDED, NO_EXPIRY,
    EXPIRED, TRADED_REGION_BELOW_THRESHOLD, SCOPE_KEY_MISMATCH,
    WALK_FORWARD_MISSING, APPROVAL_INCOMPLETE, SCOPE_BROKER_MISSING.

    Spec-dependent checks (``SPEC_HASH_MISMATCH``, ``LABEL_MISMATCH``) and the
    session broker (``SCOPE_BROKER_MISMATCH``) are checked by
    :func:`model_valid`, which knows the registered spec and the session."""
    problems: list[str] = []
    sp = record.splits
    periods = (sp.train, sp.calibration, sp.test)
    if any(a.overlaps(b) for i, a in enumerate(periods) for b in periods[i + 1:]):
        problems.append("SPLIT_OVERLAP")
    if not (sp.train.end <= sp.calibration.start and sp.calibration.end <= sp.test.start):
        problems.append("SPLIT_ORDER")
    required_gap = max(sp.embargo, sp.label_horizon, sp.max_feature_lookback)
    if (
        sp.embargo < sp.label_horizon
        or sp.embargo < sp.max_feature_lookback
        or sp.calibration.start - sp.train.end < required_gap
        or sp.test.start - sp.calibration.end < required_gap
    ):
        problems.append("EMBARGO_TOO_SHORT")
    if sp.walk_forward_folds < 1:
        problems.append("WALK_FORWARD_MISSING")
    if record.holdout_reused_for_selection:
        problems.append("HOLDOUT_REUSED")
    if not record.leakage_checks_passed:
        problems.append("FEATURE_LEAKAGE")
    for declared in (
        record.lower_bound_policy.declared_at,
        record.effective_sample_policy.declared_at,
        *(s.criteria_declared_at for s in record.stress_cases),
    ):
        if declared > sp.test_evaluated_at:
            problems.append("POLICY_DECLARED_AFTER_HOLDOUT")
            break
    if record.traded_region_min_probability < MIN_VALIDATED_PROBABILITY:
        problems.append("TRADED_REGION_BELOW_THRESHOLD")
    if record.success_lower_bound < MIN_VALIDATED_PROBABILITY:
        problems.append("LOWER_BOUND_BELOW_THRESHOLD")
    if record.success_lower_bound > record.observed_success_rate:
        problems.append("LOWER_BOUND_ABOVE_OBSERVED")
    if record.effective_sample_size < record.effective_sample_policy.min_effective_samples:
        problems.append("INSUFFICIENT_EFFECTIVE_SAMPLE")
    if record.independent_time_blocks < record.effective_sample_policy.min_independent_time_blocks:
        problems.append("INSUFFICIENT_TIME_BLOCKS")
    if record.oos_net_expectancy_r <= 0:
        problems.append("NON_POSITIVE_EXPECTANCY")
    if not record.stress_cases or any(s.passed is None for s in record.stress_cases):
        problems.append("STRESS_NOT_RUN")
    elif any(s.passed is False for s in record.stress_cases):
        problems.append("STRESS_FAILED")
    if record.dataset.candle_only and record.key.trading_style is TradingStyle.SCALPING:
        problems.append("CANDLE_ONLY_SCALPING")
    if record.trials_recorded < 1:
        problems.append("TRIALS_NOT_RECORDED")
    if record.expires_at is None:
        problems.append("NO_EXPIRY")
    elif record.expires_at <= now:
        problems.append("EXPIRED")
    if (
        record.scope.market_type is not record.key.market_type
        or record.scope.trading_style is not record.key.trading_style
        or record.scope.provider is not record.key.provider
    ):
        problems.append("SCOPE_KEY_MISMATCH")
    if record.status is ValidationStatus.APPROVED and (record.approved_at is None or not record.approved_by):
        problems.append("APPROVAL_INCOMPLETE")
    if record.scope.provider is not Provider.SIMULATED and not record.scope.broker_name:
        # Costs and execution conditions are broker-specific (spec section 15).
        problems.append("SCOPE_BROKER_MISSING")
    return tuple(problems)


@runtime_checkable
class ModelRegistry(Protocol):
    """Read-only lookup of validation records. Retraining adds CANDIDATE
    records; only an explicit, audited approval (outside the trading worker)
    can make one APPROVED. The active model of a running session is frozen
    at Start and never replaced."""

    def records_for(self, key: StrategyKey) -> Sequence[ModelValidationRecord]: ...


class NoValidatedModels:
    """Fail-closed registry: nothing is validated in this build."""

    def records_for(self, key: StrategyKey) -> Sequence[ModelValidationRecord]:
        return ()


def model_valid(
    record: ModelValidationRecord | None,
    *,
    key: StrategyKey,
    instrument: str,
    direction: Direction,
    now: datetime,
    broker_name: str | None,
    spec: ResearchSpec | None,
) -> tuple[bool, str]:
    """``(valid, code)`` for the model-validity flag. ``code`` is ``OK`` or the
    first failing reason. ``broker_name`` is the selected account's broker
    (``BrokerAccountRef.broker_name``; None for the simulator); ``spec`` is the
    registered ResearchSpec named by ``strategy_version`` (frozen at Start)."""
    if record is None:
        return False, "INSUFFICIENT_EVIDENCE"
    if record.key != key:
        return False, "MODEL_SCOPE_MISMATCH"
    sc = record.scope
    if (
        sc.market_type is not key.market_type
        or sc.trading_style is not key.trading_style
        or sc.provider is not key.provider
        or instrument not in sc.instruments
        or direction not in sc.directions
    ):
        return False, "MODEL_SCOPE_MISMATCH"
    if sc.provider is not Provider.SIMULATED and (sc.broker_name is None or sc.broker_name != broker_name):
        return False, "SCOPE_BROKER_MISMATCH"
    if spec is None or record.research_spec_id != spec.spec_id or record.research_spec_hash != spec.content_hash():
        return False, "SPEC_HASH_MISMATCH"
    if record.label_definition != spec.success_event:
        return False, "LABEL_MISMATCH"
    if record.status is not ValidationStatus.APPROVED:
        return False, "INSUFFICIENT_EVIDENCE" if record.status is not ValidationStatus.EXPIRED else "EVIDENCE_EXPIRED"
    problems = validation_problems(record, now)
    if "EXPIRED" in problems:
        return False, "EVIDENCE_EXPIRED"
    if problems:
        return False, "INSUFFICIENT_EVIDENCE"
    return True, "OK"


def evidence_gate(
    signal: EntrySignal,
    *,
    mode: Mode,
    record: ModelValidationRecord | None,
    session_key: StrategyKey,
    session_threshold: Decimal,
    expected_value: NetExpectedValue | None,
    broker_name: str | None,
    spec: ResearchSpec | None,
    now: datetime,
) -> GateDecision:
    """The evidence part of the entry gate (risk/execution gates are combined
    separately). Never consulted by protective exits. ``session_key`` is
    :func:`backend.strategies.base.session_strategy_key` of the frozen config;
    ``spec`` the registered spec whose hash was frozen at Start."""
    if mode is Mode.LIVE:
        return GateDecision.block(EVIDENCE_GATE, "LIVE_DISABLED", "live trading is disabled in this build")
    if signal.key != session_key:
        return GateDecision.block(
            EVIDENCE_GATE, "MODEL_SCOPE_MISMATCH", "signal comes from a different market/style/strategy/model"
        )
    if spec is None or signal.research_spec_hash != spec.content_hash():
        return GateDecision.block(
            EVIDENCE_GATE, "SPEC_HASH_MISMATCH", "signal was not produced by the research spec frozen at Start"
        )
    if mode is Mode.RESEARCH_SIMULATION:
        return GateDecision(
            gate=EVIDENCE_GATE,
            allowed=True,
            code="RESEARCH_UNVALIDATED",
            reason="research simulation: unvalidated hypothesis on the simulator only",
        )
    valid, code = model_valid(
        record, key=session_key, instrument=signal.canonical_symbol, direction=signal.direction, now=now,
        broker_name=broker_name, spec=spec,
    )
    if not valid:
        return GateDecision.block(EVIDENCE_GATE, code, "no approved validation evidence covers this entry")
    assert record is not None
    if signal.probability_source is not ProbabilitySource.CALIBRATED_MODEL or signal.calibrated_probability is None:
        return GateDecision.block(EVIDENCE_GATE, "UNCALIBRATED_SCORE", "signal has no calibrated probability")
    threshold = max(MIN_VALIDATED_PROBABILITY, session_threshold, record.traded_region_min_probability)
    if signal.calibrated_probability < threshold:
        return GateDecision.block(
            EVIDENCE_GATE, "CONFIDENCE_BELOW_THRESHOLD", f"calibrated probability below {threshold}"
        )
    if expected_value is None or expected_value.probability != signal.calibrated_probability:
        return GateDecision.block(
            EVIDENCE_GATE, "NEGATIVE_EXPECTED_VALUE", "no net expected value estimate for this signal"
        )
    if expected_value.net.amount <= 0:
        if expected_value.gross_edge.amount > 0:
            return GateDecision.block(
                EVIDENCE_GATE, "COSTS_EXCEED_EDGE",
                f"estimated costs {expected_value.round_trip_cost} consume the expected edge {expected_value.gross_edge}",
            )
        return GateDecision.block(
            EVIDENCE_GATE, "NEGATIVE_EXPECTED_VALUE", "estimated net expected value after costs is not positive"
        )
    return GateDecision.allow(EVIDENCE_GATE)
