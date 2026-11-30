"""Market schedule, session timing and economic-event calendar contracts
(spec sections 8, 9, 14). Implementations live in ``backend/calendars/``
(work package C).

Rules encoded in these contracts:

* Session deadline = start + ``duration_hours`` elapsed hours. Never extended;
  weekends/closures do not pause it (acceptance test 17).
* "End of day" is a wall-clock time in an IANA market timezone, so DST shifts
  move its UTC instant (acceptance test 18).
* ``MarketStatus.UNKNOWN`` is treated as closed for entries.
* Maintenance windows (``TradingScheduleSpec.maintenance`` plus windows learnt
  at runtime, e.g. cTrader ``maintenanceEndTimestamp``) close entries
  (``MarketStatus.MAINTENANCE``) and the next forced exit is before their start.
* The concrete timeline of a session (spec section 9 "Persist") is a
  :class:`SessionTimingPlan`, computed at Start for ``[started_at,
  deadline]`` and persisted on ``SessionRecord.timing_plan``; it is
  recomputed (``version + 1``) whenever the broker schedule or maintenance
  changes, never extending the deadline.
* A required event calendar that is STALE or UNAVAILABLE blocks new entries but
  never blocks exits (acceptance test 20). With no licensed calendar API in
  this build, :class:`UnavailableEventCalendar` is the only provider.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from backend.brokers.base import MaintenanceWindow
from backend.core.enums import MarketStatus
from backend.core.gates import GateDecision

__all__ = [
    "MarketHoursView",
    "TimeWindow",
    "SessionTimingPlan",
    "TradingCalendar",
    "SessionTimingSnapshot",
    "SessionTimingPolicy",
    "ImpactLevel",
    "EconomicEvent",
    "CalendarAvailability",
    "CalendarStatus",
    "RevisedTimeHandling",
    "EventPolicy",
    "EventCalendarProvider",
    "UnavailableEventCalendar",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketHoursView:
    status: MarketStatus
    as_of: datetime
    next_open: datetime | None
    next_close: datetime | None
    reason: str | None = None  # e.g. holiday name, maintenance


@dataclass(frozen=True, slots=True, kw_only=True)
class TimeWindow:
    """A concrete UTC interval ``[start, end)`` with a label for display/audit."""

    start: datetime
    end: datetime
    label: str = ""

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("window end must be after start")


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionTimingPlan:
    """Persisted session timeline (spec section 9 "Persist"). All instants UTC;
    computed from the schedule in the market timezone (DST-correct)."""

    session_id: str
    version: int
    computed_at: datetime
    started_at: datetime
    deadline: datetime  # started_at + duration_hours; identical in every version
    market_timezone: str
    entry_windows: tuple[TimeWindow, ...]
    daily_flatten_instants: tuple[datetime, ...]
    broker_closures: tuple[TimeWindow, ...]  # weekly closes + full/partial holidays
    maintenance: tuple[MaintenanceWindow, ...]
    holidays: tuple[TimeWindow, ...]  # relevant holidays (label = holiday name)


@runtime_checkable
class TradingCalendar(Protocol):
    """Instrument trading hours from broker schedule + holidays + maintenance +
    trading mode."""

    def market_hours(self, at: datetime) -> MarketHoursView: ...

    def with_maintenance(self, windows: Sequence[MaintenanceWindow]) -> "TradingCalendar":
        """Return a calendar that additionally treats ``windows`` as closed."""
        ...

    def is_open(self, at: datetime) -> bool: ...

    def next_open(self, after: datetime) -> datetime | None: ...

    def next_close(self, after: datetime) -> datetime | None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionTimingSnapshot:
    """Dashboard timing block (spec section 9 "Show")."""

    now: datetime
    started_at: datetime
    deadline: datetime
    time_remaining: timedelta  # zero after the deadline, never negative
    market: MarketHoursView
    next_entry_window_start: datetime | None
    next_forced_exit: datetime | None  # min(daily flatten, weekly close buffer, deadline)
    daily_flatten_at: datetime | None
    entries_blocked_reason: str | None


@runtime_checkable
class SessionTimingPolicy(Protocol):
    """Combines session deadline, entry windows, daily flattening and market
    closures for one session."""

    @property
    def deadline(self) -> datetime: ...

    def entry_gate(self, at: datetime, expected_holding: timedelta) -> GateDecision:
        """Allowed only if: before deadline; market open; inside the entry
        window; not within the entry cutoff before flattening; and the position
        can reasonably be managed before the next closure/flatten/deadline."""
        ...

    def forced_exit_at(self, at: datetime) -> datetime | None:
        """Next instant by which session-owned positions must be flat."""
        ...

    def snapshot(self, at: datetime) -> SessionTimingSnapshot: ...

    def plan(self, session_id: str, version: int, computed_at: datetime) -> SessionTimingPlan:
        """Concrete timeline for ``[started_at, deadline]`` to persist."""
        ...


class ImpactLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


@dataclass(frozen=True, slots=True, kw_only=True)
class EconomicEvent:
    event_id: str
    currency: str
    title: str
    impact: ImpactLevel
    scheduled_at: datetime
    revised_at: datetime | None = None
    source: str = ""


class CalendarAvailability(StrEnum):
    FRESH = "FRESH"
    STALE = "STALE"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True, kw_only=True)
class CalendarStatus:
    availability: CalendarAvailability
    checked_at: datetime
    last_updated: datetime | None
    source: str | None
    reason: str | None = None


class RevisedTimeHandling(StrEnum):
    USE_LATEST_AND_WIDEN = "USE_LATEST_AND_WIDEN"  # blackout covers original and revised times
    BLOCK_UNTIL_CONFIRMED = "BLOCK_UNTIL_CONFIRMED"


@dataclass(frozen=True, slots=True, kw_only=True)
class EventPolicy:
    """Event policy (spec section 14 "must define")."""

    policy_id: str
    relevant_currencies_from_instrument: bool  # base + quote of the traded pair
    extra_relevant_currencies: tuple[str, ...]
    minimum_impact: ImpactLevel
    blackout_before: timedelta
    blackout_after: timedelta
    exit_open_positions: bool
    revised_time_handling: RevisedTimeHandling
    calendar_required: bool
    max_staleness: timedelta
    # Behaviour when the calendar is unavailable is fixed: if calendar_required,
    # new entries are blocked and open positions remain managed.


@runtime_checkable
class EventCalendarProvider(Protocol):
    """A documented, licensed calendar source. No scraping, no invented times."""

    def status(self, now: datetime) -> CalendarStatus: ...

    def events(self, start: datetime, end: datetime, currencies: Sequence[str]) -> Sequence[EconomicEvent]:
        """Raise if status is not FRESH (callers must check status first)."""
        ...


class UnavailableEventCalendar:
    """The only calendar provider in this build: no licensed API is configured,
    so it always reports UNAVAILABLE. Any strategy whose policy requires a
    calendar is therefore blocked from new entries (fail closed)."""

    source = None

    def status(self, now: datetime) -> CalendarStatus:
        return CalendarStatus(
            availability=CalendarAvailability.UNAVAILABLE,
            checked_at=now,
            last_updated=None,
            source=None,
            reason="no licensed economic-calendar API configured",
        )

    def events(self, start: datetime, end: datetime, currencies: Sequence[str]) -> Sequence[EconomicEvent]:
        raise RuntimeError("economic calendar unavailable")
