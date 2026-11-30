"""Generic entry-gate decision shared by schedule, calendar, filter, model and
risk gates. The session engine combines gate decisions; any ``allowed=False``
blocks a *new entry* but never blocks a protective exit."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

__all__ = ["GateDecision", "combine_gates"]


@dataclass(frozen=True, slots=True, kw_only=True)
class GateDecision:
    gate: str  # e.g. "market_hours", "entry_window", "event_calendar", "spread"
    allowed: bool
    code: str  # stable machine code, e.g. "MARKET_CLOSED", "CALENDAR_STALE"
    reason: str
    next_allowed_at: datetime | None = None
    details: dict[str, str] = field(default_factory=dict)

    @classmethod
    def allow(cls, gate: str) -> "GateDecision":
        return cls(gate=gate, allowed=True, code="OK", reason="ok")

    @classmethod
    def block(cls, gate: str, code: str, reason: str, next_allowed_at: datetime | None = None) -> "GateDecision":
        return cls(gate=gate, allowed=False, code=code, reason=reason, next_allowed_at=next_allowed_at)


def combine_gates(decisions: list[GateDecision]) -> tuple[bool, list[GateDecision]]:
    """Return ``(allowed, blocking_decisions)``. An empty list is *not* allowed
    (fail closed: a caller that evaluated no gates must not open positions)."""
    if not decisions:
        return False, [GateDecision.block("none", "NO_GATES_EVALUATED", "no entry gates were evaluated")]
    blocking = [d for d in decisions if not d.allowed]
    return (not blocking), blocking
