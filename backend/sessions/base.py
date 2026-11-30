"""Session-engine contracts shared with the API/DTOs (v1.3 sections 6, 9).

* :class:`ControlCommand` - the three distinct controls plus resume and
  tightening. Each is authorised server-side and audited.
* :class:`ReadinessItem` / :class:`ReadinessPanel` - one row per readiness
  category (connection, data, strategy evidence, risk, market schedule,
  calendar, reconciliation). Every non-OK row has a plain-language ``cause``
  and ``next_action``.
* :class:`DecisionRecord` - one entry decision (approved or "why no trade"),
  persisted append-only by the engine and shown verbatim in the decision
  log. Explanations are the gate reasons recorded at decision time; nothing
  is invented after a trade, and no LLM writes these fields.
* :func:`gate_code_to_reason` - maps stable gate codes to
  :class:`~backend.core.enums.NoTradeReason`.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from backend.core.enums import DecisionOutcome, Direction, Mode, NoTradeReason
from backend.core.money import Money

__all__ = [
    "ControlCommand",
    "ReadinessCategory",
    "ReadinessStatus",
    "ReadinessItem",
    "ReadinessPanel",
    "READINESS_CATEGORIES",
    "DecisionRecord",
    "GATE_CODE_REASONS",
    "gate_code_to_reason",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)


class ControlCommand(StrEnum):
    PAUSE_ENTRIES = "PAUSE_ENTRIES"
    RESUME_ENTRIES = "RESUME_ENTRIES"  # refused once the stop latch is set
    STOP_AND_FLATTEN = "STOP_AND_FLATTEN"
    EMERGENCY_STOP = "EMERGENCY_STOP"  # highest dispatch priority; never just kills the worker
    TIGHTEN_CONFIG = "TIGHTEN_CONFIG"  # see backend.config.schema.classify_running_change


class ReadinessCategory(StrEnum):
    CONNECTION = "CONNECTION"
    DATA = "DATA"
    STRATEGY_EVIDENCE = "STRATEGY_EVIDENCE"
    RISK = "RISK"
    MARKET_SCHEDULE = "MARKET_SCHEDULE"
    CALENDAR = "CALENDAR"
    RECONCILIATION = "RECONCILIATION"


READINESS_CATEGORIES: tuple[ReadinessCategory, ...] = tuple(ReadinessCategory)


class ReadinessStatus(StrEnum):
    OK = "OK"
    WARNING = "WARNING"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"  # treated as blocked for entries
    NOT_APPLICABLE = "NOT_APPLICABLE"  # e.g. calendar not required by the strategy


class ReadinessItem(_Frozen):
    category: ReadinessCategory
    status: ReadinessStatus
    code: str  # stable machine code, e.g. "CALENDAR_UNAVAILABLE"
    cause: str  # plain language
    next_action: str | None = None
    as_of: datetime

    def model_post_init(self, __context: Any) -> None:
        if self.status in (ReadinessStatus.BLOCKED, ReadinessStatus.UNKNOWN, ReadinessStatus.WARNING):
            if not self.next_action:
                raise ValueError("a non-OK readiness item must state the next action")


class ReadinessPanel(_Frozen):
    """Exactly one item per category, in :data:`READINESS_CATEGORIES` order."""

    items: tuple[ReadinessItem, ...]
    entries_allowed: bool
    as_of: datetime

    def model_post_init(self, __context: Any) -> None:
        cats = tuple(i.category for i in self.items)
        if cats != READINESS_CATEGORIES:
            raise ValueError("readiness panel needs exactly one item per category, in order")
        blocked = any(i.status in (ReadinessStatus.BLOCKED, ReadinessStatus.UNKNOWN) for i in self.items)
        if self.entries_allowed and blocked:
            raise ValueError("entries cannot be allowed while a readiness item is blocked/unknown")


class DecisionRecord(_Frozen):
    """One decision-log row (v1.3 section 9 per-decision fields)."""

    decision_id: str
    session_id: str
    mode: Mode
    decided_at: datetime
    canonical_symbol: str | None
    direction: Direction | None
    strategy_version: str | None
    model_version: str | None
    research_spec_id: str | None
    calibrated_probability: Decimal | None  # only from a calibrated model; never an LLM
    expected_net_outcome: Money | None  # after modelled costs
    cost_estimate: Money | None  # round-trip commission + spread + slippage estimate
    risk_reservation: Money | None  # planned loss reserved (approved entries only)
    reservation_id: str | None = None
    outcome: DecisionOutcome
    reasons: tuple[NoTradeReason, ...] = ()  # empty only for ENTRY_APPROVED
    gate_codes: tuple[str, ...] = ()  # raw blocking gate codes for audit
    explanation: str  # plain-language summary composed from gate reasons at decision time
    research_unvalidated: bool = False  # RESEARCH_SIMULATION label
    intent_id: str | None = None

    def model_post_init(self, __context: Any) -> None:
        if self.outcome is DecisionOutcome.NO_TRADE and not self.reasons:
            raise ValueError("a no-trade decision must say why")
        if self.outcome is DecisionOutcome.ENTRY_APPROVED:
            if self.reasons:
                raise ValueError("an approved entry has no no-trade reasons")
            if self.risk_reservation is None or self.reservation_id is None:
                raise ValueError("an approved entry must reference its risk reservation")
            if self.mode is not Mode.RESEARCH_SIMULATION and self.calibrated_probability is None:
                raise ValueError("an operational entry requires a calibrated probability")
        if self.research_unvalidated != (self.mode is Mode.RESEARCH_SIMULATION):
            raise ValueError("research_unvalidated must be set exactly for RESEARCH_SIMULATION")


#: Stable gate code -> user-facing no-trade reason. Unknown codes map to RISK_LIMIT
#: (conservative) and keep the raw code in ``DecisionRecord.gate_codes``.
GATE_CODE_REASONS: dict[str, NoTradeReason] = {
    "INSUFFICIENT_EVIDENCE": NoTradeReason.INSUFFICIENT_EVIDENCE,
    "EVIDENCE_EXPIRED": NoTradeReason.INSUFFICIENT_EVIDENCE,
    "MODEL_SCOPE_MISMATCH": NoTradeReason.MODEL_SCOPE_MISMATCH,
    "UNCALIBRATED_SCORE": NoTradeReason.UNCALIBRATED_SCORE,
    "CONFIDENCE_BELOW_THRESHOLD": NoTradeReason.CONFIDENCE_BELOW_THRESHOLD,
    "NEGATIVE_EXPECTED_VALUE": NoTradeReason.NEGATIVE_EXPECTED_VALUE,
    "COSTS_EXCEED_EDGE": NoTradeReason.NEGATIVE_EXPECTED_VALUE,
    "SPREAD_TOO_WIDE": NoTradeReason.EXCESSIVE_SPREAD,
    "VOLATILITY_TOO_HIGH": NoTradeReason.EXCESSIVE_VOLATILITY,
    "BELOW_MINIMUM_VOLUME": NoTradeReason.INSUFFICIENT_BUDGET,
    "INSUFFICIENT_MARGIN": NoTradeReason.INSUFFICIENT_BUDGET,
    "MARGIN_BUFFER": NoTradeReason.INSUFFICIENT_BUDGET,
    "LEVERAGE_CAP": NoTradeReason.INSUFFICIENT_BUDGET,
    "NOTIONAL_EXPOSURE_CAP": NoTradeReason.INSUFFICIENT_BUDGET,
    "COMMISSION_RESERVE": NoTradeReason.INSUFFICIENT_BUDGET,
    "ACCOUNT_MARGIN_HEADROOM": NoTradeReason.MARGIN_HEADROOM,
    "RISK_LIMIT": NoTradeReason.RISK_LIMIT,
    "SESSION_LOSS_ALLOWANCE": NoTradeReason.RISK_LIMIT,
    "STALE_QUOTE": NoTradeReason.STALE_QUOTE,
    "FUTURE_TIMESTAMP": NoTradeReason.STALE_QUOTE,
    "CLOCK_UNKNOWN": NoTradeReason.CLOCK_UNHEALTHY,
    "CLOCK_UNHEALTHY": NoTradeReason.CLOCK_UNHEALTHY,
    "CONVERSION_UNAVAILABLE": NoTradeReason.CONVERSION_UNAVAILABLE,
    "CONVERSION_STALE": NoTradeReason.CONVERSION_UNAVAILABLE,
    "VALUATION_STALE": NoTradeReason.VALUATION_STALE,
    "STALE_VALUE": NoTradeReason.VALUATION_STALE,
    "MARKET_CLOSED": NoTradeReason.SCHEDULE_CLOSED,
    "OUTSIDE_ENTRY_WINDOW": NoTradeReason.SCHEDULE_CLOSED,
    "ENTRY_CUTOFF": NoTradeReason.SCHEDULE_CLOSED,
    "DEADLINE_PASSED": NoTradeReason.SCHEDULE_CLOSED,
    "CANNOT_MANAGE_BEFORE_CLOSE": NoTradeReason.SCHEDULE_CLOSED,
    "CALENDAR_STALE": NoTradeReason.CALENDAR_UNAVAILABLE,
    "CALENDAR_UNAVAILABLE": NoTradeReason.CALENDAR_UNAVAILABLE,
    "EVENT_BLACKOUT": NoTradeReason.EVENT_BLACKOUT,
    "NETTING_CONFLICT": NoTradeReason.OWNERSHIP_CONFLICT,
    "UNKNOWN_OWNERSHIP": NoTradeReason.OWNERSHIP_CONFLICT,
    "RECONCILIATION_PENDING": NoTradeReason.RECONCILIATION_PENDING,
    "ENTRIES_PAUSED": NoTradeReason.ENTRIES_PAUSED,
    "SESSION_STOPPING": NoTradeReason.SESSION_STOPPING,
    "COOLDOWN": NoTradeReason.COOLDOWN_OR_FREQUENCY,
    "FREQUENCY_LIMIT": NoTradeReason.COOLDOWN_OR_FREQUENCY,
    "CONCURRENCY_LIMIT": NoTradeReason.CONCURRENCY_LIMIT,
    "CAPABILITY_MISSING": NoTradeReason.CAPABILITY_MISSING,
    "LEASE_NOT_HELD": NoTradeReason.LEASE_NOT_HELD,
    "NO_SIGNAL": NoTradeReason.NO_SIGNAL,
    # -- revision 3.1: every code emitted by a frozen contract is mapped
    #    (tests/test_contracts_v31_smoke.py::test_every_emitted_gate_code_is_mapped) --
    "NETTING_NON_SESSION_POSITION": NoTradeReason.OWNERSHIP_CONFLICT,
    "NETTING_WOULD_REVERSE": NoTradeReason.OWNERSHIP_CONFLICT,
    "SPOT_LONG_ONLY": NoTradeReason.CAPABILITY_MISSING,
    "POSITION_MODE_UNSUPPORTED": NoTradeReason.CAPABILITY_MISSING,
    "MARGIN_UNKNOWN": NoTradeReason.INSUFFICIENT_BUDGET,
    "STOP_DISTANCE_RULE": NoTradeReason.RISK_LIMIT,
    "ABOVE_MAXIMUM_VOLUME": NoTradeReason.RISK_LIMIT,
    "INSTRUMENT_NOT_TRADABLE": NoTradeReason.CAPABILITY_MISSING,
    "DIRECTION_NOT_ALLOWED": NoTradeReason.CAPABILITY_MISSING,
    "LIVE_DISABLED": NoTradeReason.CAPABILITY_MISSING,
    "NO_GATES_EVALUATED": NoTradeReason.RISK_LIMIT,
    "SCOPE_BROKER_MISMATCH": NoTradeReason.MODEL_SCOPE_MISMATCH,
    "SPEC_HASH_MISMATCH": NoTradeReason.MODEL_SCOPE_MISMATCH,
    "LABEL_MISMATCH": NoTradeReason.INSUFFICIENT_EVIDENCE,
    "QUOTE_OUTLIER": NoTradeReason.DATA_QUALITY,
    "QUOTE_GAP": NoTradeReason.DATA_QUALITY,
    "QUOTE_INVALID": NoTradeReason.DATA_QUALITY,
    "HISTORY_NOT_WARM": NoTradeReason.DATA_QUALITY,
    "ENTRY_QUEUE_EXPIRED": NoTradeReason.STALE_QUOTE,
    "TARGET_UNRESOLVED": NoTradeReason.RECONCILIATION_PENDING,
    "LEVERAGE_CAP_EXCEEDED": NoTradeReason.INSUFFICIENT_BUDGET,
    # lead integration (2026-11-30): codes emitted by the WP-C/WP-D implementations
    "CLOSE_BUFFER": NoTradeReason.SCHEDULE_CLOSED,
    "NOT_MANAGEABLE_BEFORE_CLOSURE": NoTradeReason.SCHEDULE_CLOSED,
    "ENTRIES_NOT_PERMITTED": NoTradeReason.SESSION_STOPPING,
    "QUEUE_AGE": NoTradeReason.STALE_QUOTE,
    "ENTRY_FREQUENCY": NoTradeReason.COOLDOWN_OR_FREQUENCY,
    "EVENT_TIME_REVISED": NoTradeReason.EVENT_BLACKOUT,
    "EXCESSIVE_VOLATILITY": NoTradeReason.EXCESSIVE_VOLATILITY,
    "INSTRUMENT_UNRESOLVED": NoTradeReason.CAPABILITY_MISSING,
    "SPREAD_FILTER_MISSING": NoTradeReason.CAPABILITY_MISSING,
}


def gate_code_to_reason(code: str) -> NoTradeReason:
    return GATE_CODE_REASONS.get(code, NoTradeReason.RISK_LIMIT)
