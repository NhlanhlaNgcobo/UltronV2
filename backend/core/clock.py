"""Injectable clock. All time-dependent code takes a :class:`Clock` instead of
calling ``datetime.now()``/``time.monotonic()`` directly, so schedules, deadlines,
DST transitions and heartbeats are deterministic in tests.

All wall-clock values are timezone-aware UTC ``datetime`` objects. Market-local
times are derived with ``zoneinfo`` (the ``tzdata`` package is a pinned
dependency because Windows has no system IANA database).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "SystemClock", "ManualClock", "ensure_utc"]


def ensure_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalise aware ones to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime not allowed; use timezone-aware UTC")
    return value.astimezone(timezone.utc)


@runtime_checkable
class Clock(Protocol):
    """Source of wall-clock and monotonic time."""

    def now(self) -> datetime:
        """Current time as an aware UTC datetime."""
        ...

    def monotonic(self) -> float:
        """Monotonic seconds for measuring intervals (latency, heartbeats, rate limits).

        This is a duration counter, never a money value, so float is acceptable.
        """
        ...


class SystemClock:
    """Production clock backed by the OS."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()


class ManualClock:
    """Deterministic clock for tests and simulations. Time only moves when told."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)
        self._mono = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, delta: timedelta) -> None:
        """Move both clocks forward by ``delta`` (must be non-negative)."""
        if delta < timedelta(0):
            raise ValueError("ManualClock cannot go backwards")
        self._now += delta
        self._mono += delta.total_seconds()

    def set(self, when: datetime) -> None:
        """Jump forward to ``when`` (must not be earlier than now)."""
        when = ensure_utc(when)
        self.advance(when - self._now)
