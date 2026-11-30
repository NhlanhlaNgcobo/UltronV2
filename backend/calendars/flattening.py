"""Daily flattening instants (spec section 8; acceptance test 18).

"End of day" is a wall-clock time in the market timezone, so its UTC
instant moves with daylight saving - never a fixed UTC time. Rollover
avoidance: the flatten time is configured before the broker's rollover and
the entry cutoff stops new entries ``entry_cutoff_minutes_before_flatten``
earlier.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.config.schema import ScheduleSettings

__all__ = ["flatten_instant", "next_flatten_instant", "flatten_instants_between", "entry_window_utc"]


def _at_local(d: date, t, tz: ZoneInfo) -> datetime:
    return datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, tzinfo=tz).astimezone(timezone.utc)


def flatten_instant(d: date, schedule: ScheduleSettings) -> datetime:
    """UTC instant of the flatten time on market-local date ``d``."""
    return _at_local(d, schedule.daily_flatten_time, ZoneInfo(schedule.market_timezone))


def entry_window_utc(d: date, schedule: ScheduleSettings) -> tuple[datetime, datetime]:
    tz = ZoneInfo(schedule.market_timezone)
    return _at_local(d, schedule.entry_window_start, tz), _at_local(d, schedule.entry_window_end, tz)


def next_flatten_instant(at: datetime, schedule: ScheduleSettings) -> datetime:
    """The first flatten instant strictly after ``at``."""
    tz = ZoneInfo(schedule.market_timezone)
    d = at.astimezone(tz).date()
    for i in range(3):
        f = flatten_instant(d + timedelta(days=i), schedule)
        if f > at:
            return f
    raise RuntimeError("no flatten instant found")  # pragma: no cover


def flatten_instants_between(start: datetime, end: datetime, schedule: ScheduleSettings) -> list[datetime]:
    tz = ZoneInfo(schedule.market_timezone)
    d = start.astimezone(tz).date() - timedelta(days=1)
    out: list[datetime] = []
    last = end.astimezone(tz).date() + timedelta(days=1)
    while d <= last:
        f = flatten_instant(d, schedule)
        if start <= f <= end:
            out.append(f)
        d += timedelta(days=1)
    return out
