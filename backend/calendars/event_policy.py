"""Scheduled-event entry filter (spec section 14; acceptance test 20).

* If the policy requires the calendar and it is STALE/UNAVAILABLE, new
  entries are blocked; existing positions remain managed.
* Relevant events: currency in the instrument's base/quote (when
  ``relevant_currencies_from_instrument``) or the policy's extra list, with
  impact >= ``minimum_impact``.
* Revised times: ``USE_LATEST_AND_WIDEN`` blacks out around both the original
  and the revised time; ``BLOCK_UNTIL_CONFIRMED`` blocks while a revision is
  pending (revised_at set and different from scheduled_at).
* No invented release times: events only come from the provider.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from backend.calendars.base import (
    CalendarAvailability,
    EconomicEvent,
    EventCalendarProvider,
    EventPolicy,
    ImpactLevel,
    RevisedTimeHandling,
)
from backend.core.gates import GateDecision

__all__ = ["event_entry_gate", "should_exit_for_event", "relevant_currencies"]

GATE = "event_calendar"
_RANK = {ImpactLevel.LOW: 0, ImpactLevel.MEDIUM: 1, ImpactLevel.HIGH: 2}


def relevant_currencies(policy: EventPolicy, base: str, quote: str) -> tuple[str, ...]:
    out = list(policy.extra_relevant_currencies)
    if policy.relevant_currencies_from_instrument:
        out += [base, quote]
    return tuple(dict.fromkeys(out))


def _blackouts(ev: EconomicEvent, policy: EventPolicy) -> list[tuple[datetime, datetime]]:
    times = [ev.scheduled_at]
    if ev.revised_at is not None and ev.revised_at != ev.scheduled_at:
        times.append(ev.revised_at)
    return [(t - policy.blackout_before, t + policy.blackout_after) for t in times]


def _relevant(events: Sequence[EconomicEvent], policy: EventPolicy, ccys: Sequence[str]) -> list[EconomicEvent]:
    return [e for e in events if e.currency in ccys and _RANK[e.impact] >= _RANK[policy.minimum_impact]]


def event_entry_gate(
    policy: EventPolicy | None,
    provider: EventCalendarProvider,
    *,
    now: datetime,
    base: str,
    quote: str,
    horizon_end: datetime,
) -> GateDecision:
    if policy is None:
        return GateDecision.allow(GATE)
    status = provider.status(now)
    fresh = status.availability is CalendarAvailability.FRESH and (
        status.last_updated is not None and now - status.last_updated <= policy.max_staleness
    )
    if not fresh:
        if policy.calendar_required:
            code = "CALENDAR_UNAVAILABLE" if status.availability is CalendarAvailability.UNAVAILABLE else "CALENDAR_STALE"
            return GateDecision.block(GATE, code, f"required economic calendar is {status.availability}: "
                                      f"{status.reason or 'no fresh data'}")
        return GateDecision.allow(GATE)
    ccys = relevant_currencies(policy, base, quote)
    events = _relevant(provider.events(now - policy.blackout_after, horizon_end + policy.blackout_before, ccys),
                       policy, ccys)
    for ev in events:
        if (
            policy.revised_time_handling is RevisedTimeHandling.BLOCK_UNTIL_CONFIRMED
            and ev.revised_at is not None and ev.revised_at != ev.scheduled_at
        ):
            return GateDecision.block(GATE, "EVENT_TIME_REVISED", f"{ev.title} time revised; waiting for confirmation")
        for start, end in _blackouts(ev, policy):
            if start <= now <= end or (now <= start <= horizon_end):
                return GateDecision.block(GATE, "EVENT_BLACKOUT", f"{ev.impact} {ev.currency} event: {ev.title}", end)
    return GateDecision.allow(GATE)


def should_exit_for_event(
    policy: EventPolicy | None, provider: EventCalendarProvider, *, now: datetime, base: str, quote: str
) -> bool:
    """True when the policy exits open positions ahead of a relevant event.
    A stale calendar never forces (or blocks) an exit."""
    if policy is None or not policy.exit_open_positions:
        return False
    status = provider.status(now)
    if status.availability is not CalendarAvailability.FRESH:
        return False
    ccys = relevant_currencies(policy, base, quote)
    for ev in _relevant(provider.events(now, now + policy.blackout_before, ccys), policy, ccys):
        for start, end in _blackouts(ev, policy):
            if start <= now <= end:
                return True
    return False
