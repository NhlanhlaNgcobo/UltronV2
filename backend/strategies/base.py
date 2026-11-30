"""Strategy and research-specification contracts (spec sections 3, 7, 8, 15;
v1.3 sections 2, 3, 8).

* :class:`ResearchSpec` freezes a candidate strategy **before** any
  optimisation (v1.3 section 2). Every field is mandatory; changing any of
  them is a new ``version`` with a new :meth:`ResearchSpec.content_hash`.
  A spec is a *research hypothesis*, never a claim of profitability.
* :class:`Strategy` evaluates a frozen spec deterministically. It is cheap,
  never calls an LLM, and uses only data available at decision time.
* :class:`EntrySignal` carries an explicit direction and a probability only
  from a **calibrated model** (:class:`ProbabilitySource`). A raw score,
  indicator count, LLM opinion or weighted score is never a probability
  (v1.3 section 3). There is deliberately no LLM member: LLMs may explain
  decisions or propose offline research, but are never in the decision path
  (v1.3 section 8).
* Model validation records, the registry and the evidence gate live in
  :mod:`backend.validation.base`. Protective exits never consult any of this
  (acceptance test 24).

**Identity (revision 3.1).** ``SessionConfig.strategy_version`` is always
``"<spec_id>@<version>"`` (:func:`parse_strategy_version`). The session's
:class:`StrategyKey` is built only by :func:`session_strategy_key` from the
frozen config: ``provider`` is the *selected account's* provider
(``config.provider``, e.g. CTRADER even in PAPER when a demo account supplies
quotes; SIMULATED for a simulated account), and a null ``model_version`` is the
literal ``"none"``. The strategy registry (WP-S) receives that key:
``strategy_for(spec_id, key)``; a strategy never invents its own key.

**Data access.** :meth:`Strategy.evaluate` receives a
:class:`backend.data.base.MarketHistory` cut off at ``now``; it never keeps
its own unbounded buffer and never reads data timestamped after ``now``.
There is no signal-injection API: every ``EntrySignal`` in any mode comes from
a registered strategy through the evidence gate (test fakes live outside
``backend/``).

Milestone 6 (strategy research, calibration, validation reports) is out of
scope for this build pass: the only strategies are the documented baseline
hypotheses registered by the simulation/research package, and with no
approved validation record every operational entry fails closed.
"""

from __future__ import annotations

import abc
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from backend.brokers.base import CapabilityRequirement, InstrumentSpec, Quote
from backend.config.schema import SessionConfig, parse_strategy_version
from backend.core.enums import Direction, MarketType, OrderType, Provider, TradingStyle
from backend.core.freshness import DataFreshnessPolicy
from backend.core.money import to_decimal
from backend.data.base import MarketHistory

__all__ = [
    "StrategyKey",
    "NO_MODEL_VERSION",
    "parse_strategy_version",
    "session_strategy_key",
    "TimeoutTreatment",
    "ResearchSpec",
    "ProbabilitySource",
    "EntrySignal",
    "Strategy",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class StrategyKey:
    """Identity of one (market, style, provider, strategy, model) combination.
    ``model_version`` is ``"none"`` for a hypothesis without a calibrated model."""

    market_type: MarketType
    trading_style: TradingStyle
    provider: Provider
    strategy_version: str
    model_version: str


#: ``StrategyKey.model_version`` of a hypothesis without a calibrated model.
NO_MODEL_VERSION = "none"


def session_strategy_key(config: SessionConfig) -> StrategyKey:
    """The one way to build a session's key (frozen at Start). Raises
    ValueError when ``strategy_version`` is missing (preflight blocks
    ``STRATEGY_MISSING`` first)."""
    if not config.strategy_version:
        raise ValueError("strategy_version is required")
    parse_strategy_version(config.strategy_version)
    return StrategyKey(
        market_type=config.market_type,
        trading_style=config.trading_style,
        provider=config.provider,
        strategy_version=config.strategy_version,
        model_version=config.model_version or NO_MODEL_VERSION,
    )


class TimeoutTreatment(StrEnum):
    """How a trade that reaches ``max_hold`` without TP/SL is labelled."""

    EXIT_AT_MARKET_COUNTS_AS_FAILURE = "EXIT_AT_MARKET_COUNTS_AS_FAILURE"
    EXIT_AT_MARKET_LABEL_BY_NET_RESULT = "EXIT_AT_MARKET_LABEL_BY_NET_RESULT"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResearchSpec:
    """Versioned research specification (v1.3 section 2: every listed field).

    ``success_event`` defines the 85% event precisely (e.g. "take-profit
    executes before stop-loss within max_hold under fill policy F and cost
    model C") and must stay identical across training, calibration,
    evaluation and production. ``net_positive_event`` is reported separately
    when it differs."""

    spec_id: str
    version: str
    title: str
    market_type: MarketType
    trading_style: TradingStyle
    instruments: tuple[str, ...]
    directions: tuple[Direction, ...]
    decision_frequency: timedelta
    feature_lookbacks: Mapping[str, timedelta]
    entry_predicate: str
    entry_order_type: OrderType
    stop_calculation: str
    take_profit_calculation: str
    max_hold: timedelta
    timeout_treatment: TimeoutTreatment
    trading_schedule: str
    cost_model_id: str
    event_policy_id: str | None
    invalidation_conditions: tuple[str, ...]
    success_event: str
    data_freshness: DataFreshnessPolicy
    code_revision: str
    frozen_at: datetime
    net_positive_event: str | None = None
    #: Comparison references (v1.3 section 2): the transparent baseline and the
    #: no-trade reference are evaluated under identical costs and risk.
    baseline_spec_id: str | None = None
    is_no_trade_reference: bool = False
    #: Always True until an approved ModelValidationRecord exists; shown in the UI.
    research_hypothesis: bool = True
    notes: str = ""
    capability_requirements: CapabilityRequirement | None = None
    requires_event_calendar: bool = False

    def __post_init__(self) -> None:
        if not self.instruments or not self.directions:
            raise ValueError("instruments and directions are required")
        if self.market_type is MarketType.CRYPTO_SPOT and set(self.directions) != {Direction.LONG}:
            raise ValueError("crypto spot research specs are long-only")
        if self.decision_frequency <= timedelta(0) or self.max_hold <= timedelta(0):
            raise ValueError("decision_frequency and max_hold must be positive")
        for text_field in ("entry_predicate", "stop_calculation", "take_profit_calculation", "success_event",
                           "trading_schedule", "cost_model_id", "code_revision"):
            if not getattr(self, text_field).strip():
                raise ValueError(f"{text_field} must be stated explicitly")
        if not self.invalidation_conditions:
            raise ValueError("at least one invalidation condition is required")

    @property
    def max_feature_lookback(self) -> timedelta:
        return max(self.feature_lookbacks.values(), default=timedelta(0))

    @property
    def strategy_version(self) -> str:
        """The ``SessionConfig.strategy_version`` naming this spec."""
        return f"{self.spec_id}@{self.version}"

    def content_hash(self) -> str:
        """SHA-256 over every field except ``notes``, ``title`` and
        ``frozen_at`` (frozen-contract identity)."""
        payload = {
            "spec_id": self.spec_id,
            "version": self.version,
            "market_type": str(self.market_type),
            "trading_style": str(self.trading_style),
            "instruments": list(self.instruments),
            "directions": [str(d) for d in self.directions],
            "decision_frequency": self.decision_frequency.total_seconds(),
            "feature_lookbacks": {k: v.total_seconds() for k, v in sorted(self.feature_lookbacks.items())},
            "entry_predicate": self.entry_predicate,
            "entry_order_type": str(self.entry_order_type),
            "stop_calculation": self.stop_calculation,
            "take_profit_calculation": self.take_profit_calculation,
            "max_hold": self.max_hold.total_seconds(),
            "timeout_treatment": str(self.timeout_treatment),
            "trading_schedule": self.trading_schedule,
            "cost_model_id": self.cost_model_id,
            "event_policy_id": self.event_policy_id,
            "invalidation_conditions": list(self.invalidation_conditions),
            "success_event": self.success_event,
            "net_positive_event": self.net_positive_event,
            "data_freshness": [
                self.data_freshness.max_quote_age_ms,
                self.data_freshness.max_quote_event_age_ms,
                self.data_freshness.max_future_skew_ms,
                self.data_freshness.max_conversion_rate_age_ms,
                self.data_freshness.max_account_snapshot_age_ms,
                self.data_freshness.max_clock_offset_ms,
            ],
            "code_revision": self.code_revision,
            "baseline_spec_id": self.baseline_spec_id,
            "is_no_trade_reference": self.is_no_trade_reference,
            "requires_event_calendar": self.requires_event_calendar,
            "capability_requirements": _capability_payload(self.capability_requirements),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()


def _capability_payload(req: CapabilityRequirement | None) -> dict[str, object] | None:
    if req is None:
        return None
    return {
        "market": str(req.market),
        "directions": sorted(str(d) for d in req.directions),
        "order_types": sorted(str(o) for o in req.order_types),
        "attached_stop_loss": req.attached_stop_loss,
        "attached_take_profit": req.attached_take_profit,
        "amend_protection": req.amend_protection,
        "position_specific_close": req.position_specific_close,
        "accepts_guaranteed_stop": req.accepts_guaranteed_stop,
        "allowed_position_modes": sorted(str(m) for m in req.allowed_position_modes),
    }


class ProbabilitySource(StrEnum):
    """Where ``EntrySignal.calibrated_probability`` came from. There is no LLM
    member by design (v1.3 section 8)."""

    CALIBRATED_MODEL = "CALIBRATED_MODEL"  # a model version with an approved calibration
    NONE = "NONE"  # hypothesis rule without a calibrated probability


@dataclass(frozen=True, slots=True, kw_only=True)
class EntrySignal:
    """A proposed entry. Direction is explicit (spec section 13).

    ``inputs_as_of`` is the newest data timestamp the strategy used; it must
    be <= ``generated_at`` (no future data, v1.3 section 8)."""

    key: StrategyKey
    research_spec_id: str
    research_spec_hash: str
    canonical_symbol: str
    direction: Direction
    probability_source: ProbabilitySource
    calibrated_probability: Decimal | None
    expected_net_value_r: Decimal | None  # in R multiples after modelled costs; None if not estimated
    stop_loss: Decimal
    take_profit: Decimal | None
    max_holding_seconds: int
    generated_at: datetime
    inputs_as_of: datetime
    features: Mapping[str, str] = field(default_factory=dict)  # decimal strings, for the decision log

    def __post_init__(self) -> None:
        for name in ("calibrated_probability", "expected_net_value_r", "stop_loss", "take_profit"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, to_decimal(value))
        if self.probability_source is ProbabilitySource.NONE and self.calibrated_probability is not None:
            raise ValueError("an uncalibrated signal cannot carry a probability")
        if self.probability_source is ProbabilitySource.CALIBRATED_MODEL and self.calibrated_probability is None:
            raise ValueError("CALIBRATED_MODEL requires calibrated_probability")
        if self.calibrated_probability is not None and not (0 <= self.calibrated_probability <= 1):
            raise ValueError("probability must be within [0, 1]")
        if self.inputs_as_of > self.generated_at:
            raise ValueError("signal used data from after its decision time")
        if self.max_holding_seconds <= 0:
            raise ValueError("max_holding_seconds must be > 0")


class Strategy(abc.ABC):
    """Deterministic evaluation of one frozen :class:`ResearchSpec`."""

    key: StrategyKey
    spec: ResearchSpec
    requirements: CapabilityRequirement

    @property
    def requires_event_calendar(self) -> bool:
        return self.spec.requires_event_calendar

    @abc.abstractmethod
    def evaluate(
        self, instrument: InstrumentSpec, quote: Quote, history: MarketHistory, now: datetime
    ) -> EntrySignal | None:
        """Return a signal or None. Must be cheap and deterministic; never calls
        an LLM per tick or per execution decision (spec section 7); reads past
        data only through ``history`` (``history.as_of == now``) and sets
        ``EntrySignal.inputs_as_of`` to the newest timestamp it used."""
