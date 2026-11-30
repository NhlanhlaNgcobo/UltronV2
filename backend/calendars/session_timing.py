"""Session timing (spec sections 8-9; acceptance tests 16-18).

* ``deadline = started_at + duration_hours`` elapsed hours - never extended,
  never paused by weekends or closures.
* Entry gate: before the deadline; market OPEN; inside the market-local
  entry window; before the daily cutoff; outside the weekly-close buffer;
  and the expected holding time fits before the next forced exit.
* Forced exit = min(next daily flatten [when enforced], next market close
  minus the weekly buffer, next maintenance start, deadline).
* Crypto spot with ``allow_overnight_positions=True`` has no schedule: only
  the deadline, max holding and closures apply (PO-2, revision 3.1).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.calendars.base import (
    SessionTimingPlan,
    SessionTimingSnapshot,
    TimeWindow,
    TradingCalendar,
)
from backend.calendars.flattening import entry_window_utc, flatten_instants_between, next_flatten_instant
from backend.config.schema import ScheduleSettings
from backend.core.enums import MarketStatus
from backend.core.gates import GateDecision

__all__ = ["DefaultSessionTimingPolicy"]

GATE = "session_timing"


class DefaultSessionTimingPolicy:
    def __init__(
        self,
        *,
        started_at: datetime,
        duration_hours: int,
        schedule: ScheduleSettings | None,
        calendar: TradingCalendar,
        daily_flatten_enforced: bool = True,
    ) -> None:
        if started_at.tzinfo is None:
            raise ValueError("started_at must be timezone-aware")
        if daily_flatten_enforced and schedule is None:
            raise ValueError("a schedule is required when daily flattening is enforced")
        self.started_at = started_at.astimezone(timezone.utc)
        self._deadline = self.started_at + timedelta(hours=duration_hours)
        self.schedule = schedule
        self.calendar = calendar
        self.flatten_enforced = daily_flatten_enforced and schedule is not None

    @property
    def deadline(self) -> datetime:
        return self._deadline

    # ------------------------------------------------------------------ gates
    def _weekly_buffer(self) -> timedelta:
        return timedelta(minutes=self.schedule.weekly_close_buffer_minutes if self.schedule else 60)

    def forced_exit_at(self, at: datetime) -> datetime | None:
        candidates: list[datetime] = [self._deadline]
        if self.flatten_enforced and self.schedule is not None:
            candidates.append(next_flatten_instant(at, self.schedule))
        nc = self.calendar.next_close(at)
        if nc is not None:
            candidates.append(nc - self._weekly_buffer())
        for w in getattr(self.calendar, "maintenance", ()):
            if w.start > at:
                candidates.append(w.start)
        future = [c for c in candidates if c > at]
        return min(future) if future else None

    def entry_gate(self, at: datetime, expected_holding: timedelta) -> GateDecision:
        if at >= self._deadline:
            return GateDecision.block(GATE, "DEADLINE_PASSED", "the session deadline has passed; no new entries")
        hours = self.calendar.market_hours(at)
        if hours.status is not MarketStatus.OPEN:
            code = {
                MarketStatus.HOLIDAY: "MARKET_HOLIDAY",
                MarketStatus.MAINTENANCE: "MARKET_MAINTENANCE",
                MarketStatus.UNKNOWN: "SCHEDULE_UNKNOWN",
            }.get(hours.status, "MARKET_CLOSED")
            return GateDecision.block(GATE, code, f"market {hours.status}: {hours.reason or ''}".strip(),
                                      hours.next_open)
        if self.schedule is not None and self.flatten_enforced:
            tz = ZoneInfo(self.schedule.market_timezone)
            d = at.astimezone(tz).date()
            w_start, w_end = entry_window_utc(d, self.schedule)
            if not (w_start <= at < w_end):
                nxt = w_start if at < w_start else entry_window_utc(d + timedelta(days=1), self.schedule)[0]
                return GateDecision.block(GATE, "OUTSIDE_ENTRY_WINDOW",
                                          "outside the intraday entry window", nxt)
            flatten = next_flatten_instant(at, self.schedule)
            cutoff = flatten - timedelta(minutes=self.schedule.entry_cutoff_minutes_before_flatten)
            if at >= cutoff:
                return GateDecision.block(GATE, "ENTRY_CUTOFF", "too close to the daily flatten time")
        nc = self.calendar.next_close(at)
        if nc is not None and nc - at <= self._weekly_buffer():
            return GateDecision.block(GATE, "CLOSE_BUFFER", "too close to the next market close", None)
        forced = self.forced_exit_at(at)
        if forced is not None and at + expected_holding > forced:
            return GateDecision.block(
                GATE, "NOT_MANAGEABLE_BEFORE_CLOSURE",
                f"expected holding {expected_holding} does not fit before the next forced exit {forced.isoformat()}",
            )
        return GateDecision.allow(GATE)

    # ---------------------------------------------------------------- display
    def snapshot(self, at: datetime) -> SessionTimingSnapshot:
        hours = self.calendar.market_hours(at)
        gate = self.entry_gate(at, timedelta(0))
        nxt: datetime | None = None
        if self.schedule is not None and self.flatten_enforced:
            tz = ZoneInfo(self.schedule.market_timezone)
            d = at.astimezone(tz).date()
            for i in range(0, 10):
                ws, we = entry_window_utc(d + timedelta(days=i), self.schedule)
                if we > at and self.calendar.is_open(max(ws, at)):
                    nxt = max(ws, at)
                    break
        elif hours.status is MarketStatus.OPEN:
            nxt = at
        else:
            nxt = hours.next_open
        if nxt is not None and nxt >= self._deadline:
            nxt = None
        return SessionTimingSnapshot(
            now=at,
            started_at=self.started_at,
            deadline=self._deadline,
            time_remaining=max(self._deadline - at, timedelta(0)),
            market=hours,
            next_entry_window_start=nxt,
            next_forced_exit=self.forced_exit_at(at),
            daily_flatten_at=next_flatten_instant(at, self.schedule) if (self.schedule and self.flatten_enforced) else None,
            entries_blocked_reason=None if gate.allowed else gate.reason,
        )

    def plan(self, session_id: str, version: int, computed_at: datetime) -> SessionTimingPlan:
        start, end = self.started_at, self._deadline
        windows: list[TimeWindow] = []
        flattens: tuple[datetime, ...] = ()
        tz_name = "UTC"
        if self.schedule is not None and self.flatten_enforced:
            tz_name = self.schedule.market_timezone
            tz = ZoneInfo(tz_name)
            d = start.astimezone(tz).date()
            while True:
                ws, we = entry_window_utc(d, self.schedule)
                if ws >= end:
                    break
                s, e = max(ws, start), min(we, end)
                if e > s and self.calendar.is_open(s):
                    windows.append(TimeWindow(start=s, end=e, label=f"entry window {d.isoformat()}"))
                d += timedelta(days=1)
            flattens = tuple(flatten_instants_between(start, end, self.schedule))
        closures: list[TimeWindow] = []
        holidays: list[TimeWindow] = []
        t = start
        for _ in range(64):
            nc = self.calendar.next_close(t) if self.calendar.is_open(t) else t
            if nc is None or nc >= end:
                break
            no = self.calendar.next_open(nc)
            close_end = min(no, end) if no is not None else end
            if close_end <= nc:
                break
            mh = self.calendar.market_hours(nc)
            win = TimeWindow(start=nc, end=close_end, label=str(mh.reason or mh.status))
            (holidays if mh.status is MarketStatus.HOLIDAY else closures).append(win)
            if no is None or no >= end:
                break
            t = no
        maintenance = tuple(w for w in getattr(self.calendar, "maintenance", ()) if w.end > start and w.start < end)
        return SessionTimingPlan(
            session_id=session_id,
            version=version,
            computed_at=computed_at,
            started_at=start,
            deadline=end,
            market_timezone=tz_name,
            entry_windows=tuple(windows),
            daily_flatten_instants=flattens,
            broker_closures=tuple(closures),
            maintenance=maintenance,
            holidays=tuple(holidays),
        )
