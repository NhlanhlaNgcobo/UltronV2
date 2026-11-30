"""WP-C acceptance tests: T16, T17, T18, T20 and scenario S15."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from backend.brokers.base import HolidaySpec, MaintenanceWindow, Quote
from backend.brokers.paper.fixtures import CRYPTO_SCHEDULE, FX_SCHEDULE
from backend.calendars.base import (
    CalendarAvailability,
    CalendarStatus,
    EconomicEvent,
    EventPolicy,
    ImpactLevel,
    RevisedTimeHandling,
    UnavailableEventCalendar,
)
from backend.calendars.event_policy import event_entry_gate, should_exit_for_event
from backend.calendars.flattening import flatten_instant
from backend.calendars.session_timing import DefaultSessionTimingPolicy
from backend.calendars.timezones import to_iana
from backend.calendars.trading_calendar import ScheduleCalendar
from backend.config.schema import FilterSettings, ScheduleSettings
from backend.brokers.paper.fixtures import paper_instrument_specs
from backend.core.enums import MarketStatus
from backend.core.errors import ConversionUnavailableError
from backend.core.freshness import DataFreshnessPolicy, quote_freshness_gate
from backend.data.history import QuoteHistory, QuoteQualityMonitor
from backend.data.base import PriceSide
from backend.filters.spread_volatility import spread_gate, volatility_gate
from backend.risk.base import ConversionPurpose
from backend.risk.currency_conversion import QuoteCurrencyConverter

UTC = timezone.utc
SCHED = ScheduleSettings(market_timezone="America/New_York", entry_window_start=time(3, 0),
                         entry_window_end=time(15, 30), daily_flatten_time=time(16, 45))


def _policy(start: datetime, hours: int = 72) -> DefaultSessionTimingPolicy:
    return DefaultSessionTimingPolicy(started_at=start, duration_hours=hours, schedule=SCHED,
                                      calendar=ScheduleCalendar(FX_SCHEDULE))


@pytest.mark.acceptance(16)
def test_t16_market_closure_blocks_entries() -> None:
    cal = ScheduleCalendar(FX_SCHEDULE)
    saturday = datetime(2026, 11, 28, 15, 0, tzinfo=UTC)
    assert cal.market_hours(saturday).status is MarketStatus.CLOSED
    pol = _policy(datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    g = pol.entry_gate(saturday, timedelta(minutes=10))
    assert not g.allowed and g.code == "MARKET_CLOSED"
    assert g.next_allowed_at == datetime(2026, 11, 29, 22, 0, tzinfo=UTC)  # Sun 17:00 New York (EST)
    # holidays and maintenance also close entries
    hol = ScheduleCalendar(FX_SCHEDULE.__class__(timezone="America/New_York",
                                                 weekly_intervals=FX_SCHEDULE.weekly_intervals,
                                                 holidays=(HolidaySpec(name="Christmas", holiday_date=datetime(2026, 12, 25).date(),
                                                                       recurring_yearly=True, timezone="America/New_York"),)))
    assert hol.market_hours(datetime(2027, 12, 25, 15, 0, tzinfo=UTC)).status is MarketStatus.HOLIDAY
    mw = MaintenanceWindow(start=datetime(2026, 11, 25, 10, tzinfo=UTC), end=datetime(2026, 11, 25, 11, tzinfo=UTC),
                           source="test")
    assert cal.with_maintenance([mw]).market_hours(datetime(2026, 11, 25, 10, 30, tzinfo=UTC)).status \
        is MarketStatus.MAINTENANCE


@pytest.mark.acceptance(17)
def test_t17_72_hour_session_does_not_extend_over_weekend() -> None:
    start = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)  # Friday
    pol = _policy(start, 72)
    assert pol.deadline == start + timedelta(hours=72)  # Monday 14:00 UTC, weekend not paused
    snap = pol.snapshot(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    assert snap.deadline == pol.deadline
    assert snap.time_remaining == pol.deadline - datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    after = pol.deadline + timedelta(minutes=1)
    assert pol.entry_gate(after, timedelta(0)).code == "DEADLINE_PASSED"
    assert pol.snapshot(after).time_remaining == timedelta(0)
    plan = pol.plan("s1", 1, start)
    assert plan.deadline == pol.deadline
    assert any("CLOSED" in w.label or "outside" in w.label for w in plan.broker_closures)
    assert all(w.end <= pol.deadline for w in plan.entry_windows)


@pytest.mark.acceptance(18)
def test_t18_daily_flatten_respects_daylight_saving() -> None:
    before = flatten_instant(datetime(2026, 3, 6).date(), SCHED)  # EST (UTC-5)
    after = flatten_instant(datetime(2026, 3, 9).date(), SCHED)  # EDT (UTC-4), DST began 8 March
    assert before == datetime(2026, 3, 6, 21, 45, tzinfo=UTC)
    assert after == datetime(2026, 3, 9, 20, 45, tzinfo=UTC)
    pol = _policy(datetime(2026, 3, 9, 13, 0, tzinfo=UTC), 24)
    assert pol.forced_exit_at(datetime(2026, 3, 9, 13, 0, tzinfo=UTC)) == datetime(2026, 3, 9, 20, 45, tzinfo=UTC)
    # entry cutoff 30 min before flatten in local time
    assert pol.entry_gate(datetime(2026, 3, 9, 20, 20, tzinfo=UTC), timedelta(0)).code in {
        "OUTSIDE_ENTRY_WINDOW", "ENTRY_CUTOFF"}


class _FakeCalendar:
    def __init__(self, availability, updated, events=()):
        self.availability, self.updated, self._events = availability, updated, list(events)

    def status(self, now):
        return CalendarStatus(availability=self.availability, checked_at=now, last_updated=self.updated,
                              source="licensed-test-feed")

    def events(self, start, end, currencies):
        return [e for e in self._events if start <= (e.revised_at or e.scheduled_at) <= end]


POLICY = EventPolicy(policy_id="hi-impact", relevant_currencies_from_instrument=True, extra_relevant_currencies=(),
                     minimum_impact=ImpactLevel.HIGH, blackout_before=timedelta(minutes=30),
                     blackout_after=timedelta(minutes=15), exit_open_positions=True,
                     revised_time_handling=RevisedTimeHandling.USE_LATEST_AND_WIDEN, calendar_required=True,
                     max_staleness=timedelta(hours=6))


@pytest.mark.acceptance(20)
def test_t20_stale_required_calendar_blocks_entries_not_exits() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    stale = _FakeCalendar(CalendarAvailability.FRESH, now - timedelta(days=1))
    g = event_entry_gate(POLICY, stale, now=now, base="EUR", quote="USD", horizon_end=now + timedelta(minutes=15))
    assert not g.allowed and g.code == "CALENDAR_STALE"
    assert should_exit_for_event(POLICY, stale, now=now, base="EUR", quote="USD") is False
    g2 = event_entry_gate(POLICY, UnavailableEventCalendar(), now=now, base="EUR", quote="USD",
                          horizon_end=now + timedelta(minutes=15))
    assert g2.code == "CALENDAR_UNAVAILABLE"
    nfp = EconomicEvent(event_id="e1", currency="USD", title="Employment report", impact=ImpactLevel.HIGH,
                        scheduled_at=now + timedelta(minutes=10), source="licensed-test-feed")
    fresh = _FakeCalendar(CalendarAvailability.FRESH, now, [nfp])
    g3 = event_entry_gate(POLICY, fresh, now=now, base="EUR", quote="USD", horizon_end=now + timedelta(minutes=15))
    assert g3.code == "EVENT_BLACKOUT"
    assert should_exit_for_event(POLICY, fresh, now=now, base="EUR", quote="USD") is True


@pytest.mark.scenario(15)
def test_s15_stale_quotes_missing_rates_and_calendar_failure_block_entries() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    pol = DataFreshnessPolicy(max_quote_age_ms=2000, max_quote_event_age_ms=3000)
    g = quote_freshness_gate(event_time=now - timedelta(seconds=10), received_at=now - timedelta(seconds=10),
                             now=now, policy=pol)
    assert g.code == "STALE_QUOTE"
    conv = QuoteCurrencyConverter(pairs={}, quote_lookup=lambda _i: None, now=lambda: now,
                                  max_age=timedelta(seconds=5))
    with pytest.raises(ConversionUnavailableError):
        conv.rate("JPY", "ZAR", ConversionPurpose.RISK)
    g2 = event_entry_gate(POLICY, UnavailableEventCalendar(), now=now, base="EUR", quote="USD",
                          horizon_end=now + timedelta(minutes=5))
    assert not g2.allowed


def test_spread_filter_and_missing_filter_fail_closed() -> None:
    spec = paper_instrument_specs("a")["EURUSD"]
    now = datetime(2026, 11, 25, 12, tzinfo=UTC)
    q = Quote(instrument_id=spec.broker_instrument_id, bid=Decimal("1.08000"), ask=Decimal("1.08030"), time=now,
              received_at=now)
    assert spread_gate(q, spec, FilterSettings(max_spread_pips=Decimal("1.5"))).code == "EXCESSIVE_SPREAD"
    assert spread_gate(q, spec, FilterSettings(max_spread_pips=Decimal("5"))).allowed
    assert spread_gate(q, spec, None).code == "SPREAD_FILTER_MISSING"


def test_volatility_gate_and_history_point_in_time() -> None:
    h = QuoteHistory()
    t0 = datetime(2026, 11, 25, 12, tzinfo=UTC)
    for i in range(120):
        p = Decimal("1.08000") + Decimal(i % 3) * Decimal("0.00001")
        h.append("EURUSD", Quote(instrument_id="x", bid=p, ask=p + Decimal("0.0001"), time=t0 + timedelta(seconds=i),
                                 received_at=t0 + timedelta(seconds=i)))
    view = h.view(t0 + timedelta(seconds=60))
    assert all(q.time <= view.as_of for q in view.quotes("EURUSD", t0))
    bars = view.bars("EURUSD", timedelta(seconds=10), 5, PriceSide.BID)
    assert bars and all(b.end <= view.as_of for b in bars)
    mids = [q.mid for q in view.quotes("EURUSD", t0)]
    assert volatility_gate(mids[-10:], mids, FilterSettings(max_volatility_ratio=Decimal("3"))).allowed
    assert volatility_gate(mids[:2], mids, FilterSettings(max_volatility_ratio=Decimal("3"))).code == "HISTORY_NOT_WARM"


def test_quote_quality_monitor_gap_and_outlier() -> None:
    m = QuoteQualityMonitor(max_gap=timedelta(seconds=5))
    t0 = datetime(2026, 11, 25, 12, tzinfo=UTC)
    for i in range(30):
        p = Decimal("1.08000") + Decimal(i % 2) * Decimal("0.00001")
        m.observe("EURUSD", Quote(instrument_id="x", bid=p, ask=p + Decimal("0.0001"), time=t0, received_at=t0))
    out = m.observe("EURUSD", Quote(instrument_id="x", bid=Decimal("1.20"), ask=Decimal("1.2001"), time=t0,
                                    received_at=t0))
    assert out.code == "QUOTE_OUTLIER"
    assert m.gate("EURUSD", t0 + timedelta(seconds=10)).code == "QUOTE_GAP"


def test_crypto_always_open_and_timezone_mapping() -> None:
    cal = ScheduleCalendar(CRYPTO_SCHEDULE)
    assert cal.is_open(datetime(2026, 11, 28, 3, tzinfo=UTC))
    assert to_iana("Eastern Standard Time") == "America/New_York"
    assert to_iana("Mars/Olympus") is None
    assert ScheduleCalendar(FX_SCHEDULE.__class__(timezone="Mars/Olympus")).market_hours(
        datetime(2026, 11, 25, tzinfo=UTC)).status is MarketStatus.UNKNOWN
    pol = DefaultSessionTimingPolicy(started_at=datetime(2026, 11, 28, tzinfo=UTC), duration_hours=24, schedule=None,
                                     calendar=cal, daily_flatten_enforced=False)
    assert pol.entry_gate(datetime(2026, 11, 28, 5, tzinfo=UTC), timedelta(hours=1)).allowed
    assert pol.forced_exit_at(datetime(2026, 11, 28, 5, tzinfo=UTC)) == pol.deadline
