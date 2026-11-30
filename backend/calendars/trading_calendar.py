"""Trading calendar from a broker :class:`TradingScheduleSpec` (spec
sections 8-9; acceptance tests 16-18).

* Weekly intervals are seconds from Sunday 00:00 **local wall time** in the
  schedule timezone, so DST is handled by ``zoneinfo``.
* Holidays close the whole local day (or a partial window); recurring
  holidays repeat yearly by month/day.
* Maintenance windows (UTC instants) close entries (``MAINTENANCE``).
* Only ``TradingAvailability.ENABLED`` is open for entries; an unmappable
  timezone yields ``UNKNOWN`` (closed for entries).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.brokers.base import HolidaySpec, MaintenanceWindow, TradingScheduleSpec
from backend.calendars.base import MarketHoursView
from backend.calendars.timezones import to_iana
from backend.core.enums import MarketStatus, TradingAvailability

__all__ = ["ScheduleCalendar"]

_HORIZON_DAYS = 16


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(timezone.utc)


class ScheduleCalendar:
    """Implements :class:`backend.calendars.base.TradingCalendar`."""

    def __init__(
        self,
        schedule: TradingScheduleSpec,
        availability: TradingAvailability = TradingAvailability.ENABLED,
        extra_maintenance: Sequence[MaintenanceWindow] = (),
    ) -> None:
        self.schedule = schedule
        self.availability = availability
        self.maintenance: tuple[MaintenanceWindow, ...] = tuple(schedule.maintenance) + tuple(extra_maintenance)
        iana = to_iana(schedule.timezone)
        self._tz = ZoneInfo(iana) if iana else None
        self.timezone_name = iana

    # -- protocol -------------------------------------------------------------
    def with_maintenance(self, windows: Sequence[MaintenanceWindow]) -> "ScheduleCalendar":
        return ScheduleCalendar(self.schedule, self.availability, tuple(self.maintenance) + tuple(windows))

    def is_open(self, at: datetime) -> bool:
        return self._status(at)[0] is MarketStatus.OPEN

    def market_hours(self, at: datetime) -> MarketHoursView:
        status, reason = self._status(at)
        return MarketHoursView(
            status=status, as_of=at, next_open=self.next_open(at) if status is not MarketStatus.OPEN else None,
            next_close=self.next_close(at) if status is MarketStatus.OPEN else None, reason=reason,
        )

    def next_open(self, after: datetime) -> datetime | None:
        return self._next_change(after, want_open=True)

    def next_close(self, after: datetime) -> datetime | None:
        return self._next_change(after, want_open=False)

    # -- internals --------------------------------------------------------------
    def _status(self, at: datetime) -> tuple[MarketStatus, str | None]:
        at = _utc(at)
        if self._tz is None:
            return MarketStatus.UNKNOWN, f"unmappable schedule timezone {self.schedule.timezone!r}"
        for w in self.maintenance:
            if w.start <= at < w.end:
                return MarketStatus.MAINTENANCE, f"maintenance ({w.source})"
        if self.availability is not TradingAvailability.ENABLED:
            return MarketStatus.CLOSED, f"instrument trading {self.availability}"
        local = at.astimezone(self._tz)
        for h in self.schedule.holidays:
            if self._holiday_covers(h, at):
                return MarketStatus.HOLIDAY, h.name
        if self.schedule.always_open:
            return MarketStatus.OPEN, None
        secs = ((local.weekday() + 1) % 7) * 86400 + local.hour * 3600 + local.minute * 60 + local.second
        for iv in self.schedule.weekly_intervals:
            if iv.start_second <= secs < iv.end_second:
                return MarketStatus.OPEN, None
        return MarketStatus.CLOSED, "outside trading hours"

    def _holiday_covers(self, h: HolidaySpec, at: datetime) -> bool:
        tz = ZoneInfo(to_iana(h.timezone) or "UTC")
        local = at.astimezone(tz)
        d = local.date()
        if h.recurring_yearly:
            hit = (d.month, d.day) == (h.holiday_date.month, h.holiday_date.day)
        else:
            hit = d == h.holiday_date
        if not hit:
            return False
        if h.start_second is None or h.end_second is None:
            return True
        secs = local.hour * 3600 + local.minute * 60 + local.second
        return h.start_second <= secs < h.end_second

    def _boundaries(self, after: datetime) -> list[datetime]:
        """Candidate instants where status may change, in [after, after+horizon]."""
        assert self._tz is not None
        tz = self._tz
        out: set[datetime] = set()
        local_after = after.astimezone(tz)
        # Sunday 00:00 local of the week containing ``after``
        sunday = (local_after - timedelta(days=(local_after.weekday() + 1) % 7)).date()
        for week in range(-1, _HORIZON_DAYS // 7 + 2):
            base = sunday + timedelta(days=7 * week)
            for iv in self.schedule.weekly_intervals:
                for sec in (iv.start_second, iv.end_second):
                    day = base + timedelta(days=sec // 86400)
                    rem = sec % 86400
                    local_dt = datetime.combine(day, time(rem // 3600, (rem % 3600) // 60, rem % 60), tzinfo=tz)
                    out.add(_utc(local_dt))
        # local midnights (holiday edges) for every day in the horizon
        start_day = local_after.date() - timedelta(days=1)
        for i in range(_HORIZON_DAYS + 2):
            d = start_day + timedelta(days=i)
            out.add(_utc(datetime.combine(d, time(0, 0), tzinfo=tz)))
            for h in self.schedule.holidays:
                if h.start_second is not None and h.end_second is not None:
                    htz = ZoneInfo(to_iana(h.timezone) or "UTC")
                    for s in (h.start_second, h.end_second):
                        out.add(_utc(datetime.combine(d, time(s // 3600, (s % 3600) // 60, s % 60), tzinfo=htz)))
        for w in self.maintenance:
            out.add(w.start)
            out.add(w.end)
        limit = after + timedelta(days=_HORIZON_DAYS)
        return sorted(t for t in out if after < t <= limit)

    def _next_change(self, after: datetime, *, want_open: bool) -> datetime | None:
        after = _utc(after)
        if self._tz is None:
            return None
        if self.schedule.always_open and not self.schedule.holidays and not self.maintenance:
            return None
        for t in self._boundaries(after):
            if self.is_open(t) == want_open:
                return t
        return None

