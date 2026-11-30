"""Data freshness, timestamp hygiene and clock health (v1.3 section 8).

Every quote, conversion rate and account figure used for a decision carries
an **event time** (source/broker timestamp) and a **receive time** (local).
Entry decisions require explicit freshness thresholds per strategy
(:class:`DataFreshnessPolicy`, also carried by each ``ResearchSpec``); the
engine applies the *stricter* of the session's ``ExecutionPolicy`` and the
strategy's policy (:meth:`DataFreshnessPolicy.stricter`).

Fail-closed rules (pure functions here, shared by every package):

* a quote whose event time is in the future beyond ``max_future_skew_ms``
  (relative to its receive time) is rejected - it cannot leak into a decision;
* quote age is measured from ``received_at`` **and** from event time; either
  exceeding its threshold blocks entries (``STALE_QUOTE``);
* clock health other than ``OK`` blocks entries (``CLOCK_UNHEALTHY``);
* none of this ever blocks a protective exit (exits use the best available
  price and are reconciled afterwards).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from backend.core.gates import GateDecision

__all__ = [
    "DataFreshnessPolicy",
    "ClockHealthStatus",
    "ClockHealth",
    "TimestampedValue",
    "quote_freshness_gate",
    "value_freshness_gate",
    "clock_gate",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class DataFreshnessPolicy:
    """Explicit freshness thresholds (milliseconds) for one strategy/session."""

    max_quote_age_ms: int  # now - received_at
    max_quote_event_age_ms: int  # now - event time (source timestamp)
    max_future_skew_ms: int = 500  # event time may exceed receive time by at most this
    max_conversion_rate_age_ms: int = 5_000
    max_account_snapshot_age_ms: int = 30_000
    max_clock_offset_ms: int = 1_000  # |local - reference| allowed

    def __post_init__(self) -> None:
        for name in (
            "max_quote_age_ms",
            "max_quote_event_age_ms",
            "max_future_skew_ms",
            "max_conversion_rate_age_ms",
            "max_account_snapshot_age_ms",
            "max_clock_offset_ms",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0")

    def stricter(self, other: "DataFreshnessPolicy") -> "DataFreshnessPolicy":
        """Field-wise minimum (the stricter threshold wins)."""
        return DataFreshnessPolicy(
            max_quote_age_ms=min(self.max_quote_age_ms, other.max_quote_age_ms),
            max_quote_event_age_ms=min(self.max_quote_event_age_ms, other.max_quote_event_age_ms),
            max_future_skew_ms=min(self.max_future_skew_ms, other.max_future_skew_ms),
            max_conversion_rate_age_ms=min(self.max_conversion_rate_age_ms, other.max_conversion_rate_age_ms),
            max_account_snapshot_age_ms=min(self.max_account_snapshot_age_ms, other.max_account_snapshot_age_ms),
            max_clock_offset_ms=min(self.max_clock_offset_ms, other.max_clock_offset_ms),
        )


class ClockHealthStatus(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"  # offset above threshold
    UNKNOWN = "UNKNOWN"  # no reference sample yet: blocks entries


@dataclass(frozen=True, slots=True, kw_only=True)
class ClockHealth:
    """Local clock vs a reference (e.g. broker server timestamps, NTP)."""

    status: ClockHealthStatus
    checked_at: datetime
    offset_ms: int | None  # local - reference; None when unknown
    reference: str | None = None  # e.g. "ctrader-server-time"

    @classmethod
    def evaluate(cls, offset_ms: int | None, checked_at: datetime, policy: DataFreshnessPolicy,
                 reference: str | None = None) -> "ClockHealth":
        if offset_ms is None:
            return cls(status=ClockHealthStatus.UNKNOWN, checked_at=checked_at, offset_ms=None, reference=reference)
        status = ClockHealthStatus.OK if abs(offset_ms) <= policy.max_clock_offset_ms else ClockHealthStatus.DEGRADED
        return cls(status=status, checked_at=checked_at, offset_ms=offset_ms, reference=reference)


@dataclass(frozen=True, slots=True, kw_only=True)
class TimestampedValue:
    """Provenance of any non-quote input (conversion rate, account figure,
    calendar status): event time, receive time and source."""

    name: str
    event_time: datetime | None
    received_at: datetime
    source: str


def _ms(delta: timedelta) -> float:
    return delta.total_seconds() * 1000


def quote_freshness_gate(
    *, event_time: datetime, received_at: datetime, now: datetime, policy: DataFreshnessPolicy,
    gate: str = "quote_freshness",
) -> GateDecision:
    """Entry gate for one quote (``Quote.time`` = event time, ``Quote.received_at``)."""
    if _ms(event_time - received_at) > policy.max_future_skew_ms:
        return GateDecision.block(gate, "FUTURE_TIMESTAMP", "quote event time is in the future")
    if received_at > now:
        return GateDecision.block(gate, "FUTURE_TIMESTAMP", "quote receive time is after the decision time")
    if _ms(now - received_at) > policy.max_quote_age_ms:
        return GateDecision.block(gate, "STALE_QUOTE", "quote is older than the freshness threshold")
    if _ms(now - event_time) > policy.max_quote_event_age_ms:
        return GateDecision.block(gate, "STALE_QUOTE", "quote source timestamp is older than the threshold")
    return GateDecision.allow(gate)


def value_freshness_gate(value: TimestampedValue, *, now: datetime, max_age_ms: int, gate: str) -> GateDecision:
    """Generic staleness gate (conversion rates, account snapshots)."""
    if value.received_at > now:
        return GateDecision.block(gate, "FUTURE_TIMESTAMP", f"{value.name} receive time is after now")
    if _ms(now - value.received_at) > max_age_ms:
        return GateDecision.block(gate, "STALE_VALUE", f"{value.name} is stale")
    return GateDecision.allow(gate)


def clock_gate(health: ClockHealth | None, gate: str = "clock_health") -> GateDecision:
    if health is None or health.status is ClockHealthStatus.UNKNOWN:
        return GateDecision.block(gate, "CLOCK_UNKNOWN", "clock health has not been established")
    if health.status is not ClockHealthStatus.OK:
        return GateDecision.block(gate, "CLOCK_UNHEALTHY", "local clock offset exceeds the threshold")
    return GateDecision.allow(gate)
