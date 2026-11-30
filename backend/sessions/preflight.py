"""Preflight (spec sections 4, 10, 17; v1.3 sections 3, 9).

Start is refused while any BLOCKER exists. Every issue has a plain-language
``message`` and a ``next_action``. Nothing here ever raises the allocation,
leverage or loosens a stop to make a check pass.
"""

from __future__ import annotations


from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from backend.brokers.base import (
    AccountSnapshot,
    BrokerAccountRef,
    BrokerCapabilities,
    CapabilityRequirement,
    InstrumentSpec,
    Quote,
    missing_capabilities,
    missing_instrument_capabilities,
)
from backend.calendars.session_timing import DefaultSessionTimingPolicy
from backend.calendars.timezones import to_iana
from backend.calendars.trading_calendar import ScheduleCalendar
from backend.config.schema import (
    ModelReadiness,
    PreflightCode,
    PreflightIssue,
    PreflightResult,
    PreflightReview,
    PreflightSeverity,
    ReadinessFlags,
    SessionConfig,
)
from backend.core.enums import Direction, MarketStatus, MarketType, Mode
from backend.core.money import Money
from backend.core.safety import account_environment_permitted
from backend.risk.base import SizingBlockerCode, SizingRequest
from backend.risk.currency_conversion import QuoteCurrencyConverter
from backend.risk.margin import RuleMarginCalculator
from backend.risk.sizing import DefaultPositionSizer
from backend.strategies.base import ResearchSpec

__all__ = ["PreflightInputs", "run_preflight"]

B, W, I = PreflightSeverity.BLOCKER, PreflightSeverity.WARNING, PreflightSeverity.INFO

_SIZING_TO_PREFLIGHT = {
    SizingBlockerCode.BELOW_MINIMUM_VOLUME: PreflightCode.BELOW_MINIMUM_VOLUME,
    SizingBlockerCode.LEVERAGE_CAP: PreflightCode.LEVERAGE_CAP_EXCEEDED,
    SizingBlockerCode.INSUFFICIENT_MARGIN: PreflightCode.INSUFFICIENT_MARGIN,
    SizingBlockerCode.MARGIN_BUFFER: PreflightCode.INSUFFICIENT_MARGIN,
    SizingBlockerCode.MARGIN_UNKNOWN: PreflightCode.MARGIN_UNKNOWN,
    SizingBlockerCode.STOP_DISTANCE_RULE: PreflightCode.STOP_DISTANCE_RULE,
    SizingBlockerCode.CONVERSION_UNAVAILABLE: PreflightCode.CONVERSION_UNAVAILABLE,
    SizingBlockerCode.CONVERSION_STALE: PreflightCode.CONVERSION_UNAVAILABLE,
    SizingBlockerCode.ACCOUNT_MARGIN_HEADROOM: PreflightCode.ACCOUNT_MARGIN_HEADROOM,
    SizingBlockerCode.INSTRUMENT_NOT_TRADABLE: PreflightCode.INSTRUMENT_NOT_TRADABLE,
    SizingBlockerCode.DIRECTION_NOT_ALLOWED: PreflightCode.DIRECTION_NOT_SUPPORTED,
    SizingBlockerCode.RISK_LIMIT: PreflightCode.BELOW_MINIMUM_VOLUME,
    SizingBlockerCode.SESSION_LOSS_ALLOWANCE: PreflightCode.BELOW_MINIMUM_VOLUME,
    SizingBlockerCode.COMMISSION_RESERVE: PreflightCode.COSTS_EXCEED_EDGE,
}


@dataclass
class PreflightInputs:
    config: SessionConfig
    now: datetime
    account: BrokerAccountRef | None
    capabilities: BrokerCapabilities | None
    specs: dict[str, InstrumentSpec]  # canonical -> spec (incl. conversion pairs)
    quotes: dict[str, Quote]  # instrument id -> quote
    account_snapshot: AccountSnapshot | None
    research_spec: ResearchSpec | None
    model_record_available: bool = False
    account_in_use_by: str | None = None
    adapter_available: bool = True
    adapter_reason: str = ""


def _issue(code: PreflightCode, sev: PreflightSeverity, msg: str, nxt: str | None = None,
           instrument: str | None = None, **details: str) -> PreflightIssue:
    return PreflightIssue(code=code, severity=sev, message=msg, next_action=nxt, instrument=instrument,
                          details={k: str(v) for k, v in details.items()})


def run_preflight(inp: PreflightInputs) -> PreflightResult:  # noqa: C901 - a checklist
    c = inp.config
    issues: list[PreflightIssue] = []
    add = issues.append
    ccy = c.account_currency

    if c.mode is Mode.LIVE:
        add(_issue(PreflightCode.LIVE_DISABLED, B, "Live trading is disabled in this build.",
                   "Use Paper simulation or Broker demo."))
    if not inp.adapter_available:
        add(_issue(PreflightCode.BROKER_UNAVAILABLE, B, f"The selected provider is unavailable: {inp.adapter_reason}",
                   "Check Settings -> API keys and the connection status."))
    if c.risk is None:
        add(_issue(PreflightCode.RISK_SETTINGS_MISSING, B, "Risk settings (risk per trade, slippage allowance) are missing.",
                   "Fill in the risk step."))
    if c.execution is None:
        add(_issue(PreflightCode.EXECUTION_POLICY_MISSING, B, "Execution policy (maximum holding time) is missing.",
                   "Fill in the execution step."))
    if c.maximum_session_loss is None:
        add(_issue(PreflightCode.MAX_SESSION_LOSS_MISSING, B, "Maximum session loss is required.",
                   "Set a maximum session loss no larger than the starting allocation."))
    if c.schedule_required() and c.schedule is None:
        add(_issue(PreflightCode.SCHEDULE_MISSING, B, "An intraday schedule (entry window and daily flatten time) is required.",
                   "Fill in the schedule step."))
    if c.market_type is MarketType.FOREX and (c.filters is None or c.filters.max_spread_pips is None):
        add(_issue(PreflightCode.SPREAD_FILTER_MISSING, B, "Forex sessions need a maximum spread filter.",
                   "Set a maximum spread in pips."))
    spec = inp.research_spec
    if c.strategy_version is None:
        add(_issue(PreflightCode.STRATEGY_MISSING, B, "No strategy selected.", "Choose a registered strategy version."))
    elif spec is None:
        add(_issue(PreflightCode.STRATEGY_SPEC_UNKNOWN, B, f"Strategy {c.strategy_version} is not registered for "
                   f"{c.trading_style}.", "Choose one of the listed strategies."))
    elif spec.market_type is not c.market_type:
        add(_issue(PreflightCode.MODEL_MARKET_MISMATCH, B, "The strategy was built for a different market.",
                   "Choose a strategy for this market."))
    if spec is not None and any(i not in spec.instruments for i in c.allowed_instruments):
        add(_issue(PreflightCode.INSTRUMENT_CAPABILITY_MISSING, B,
                   f"The strategy covers only {', '.join(spec.instruments)}.", "Remove the other instruments."))

    acct = inp.account
    if acct is None:
        add(_issue(PreflightCode.ACCOUNT_NOT_SELECTED, B, "No account selected.", "Select an account explicitly."))
    else:
        if c.market_type not in acct.supported_markets:
            add(_issue(PreflightCode.ACCOUNT_MARKET_MISMATCH, B,
                       f"The account {acct.display_name} does not support {c.market_type}.",
                       "Select a forex broker account for forex, or an exchange account for crypto."))
        if not account_environment_permitted(c.mode, acct.environment):
            add(_issue(PreflightCode.ACCOUNT_ENVIRONMENT_MISMATCH, B,
                       f"A {acct.environment} account cannot be used in {c.mode} mode.",
                       "Demo and live accounts are never mixed; choose a matching account or mode."))
        if acct.currency is not None and acct.currency != ccy:
            add(_issue(PreflightCode.ACCOUNT_CURRENCY_MISMATCH, B,
                       f"The account currency is {acct.currency}, but the session is set up in {ccy}.",
                       f"Set the session currency to {acct.currency}; the target is frozen in the account currency."))
        if not acct.selectable:
            add(_issue(PreflightCode.ACCOUNT_NOT_TRADABLE, B, acct.refusal_reason or "This account cannot be used.",
                       "Choose another account."))
        if c.mode is Mode.BROKER_DEMO and not acct.can_trade:
            add(_issue(PreflightCode.TRADING_SCOPE_MISSING, B,
                       "The connection was authorised for viewing only, not trading.",
                       "Reconnect the broker and grant the trading permission, or use Paper mode."))
    if inp.account_in_use_by:
        add(_issue(PreflightCode.ACCOUNT_IN_USE, B, f"Session {inp.account_in_use_by} is already trading this account.",
                   "Stop that session first; one session owns an execution account at a time."))

    req: CapabilityRequirement | None = None
    if spec is not None and spec.capability_requirements is not None:
        req = CapabilityRequirement(market=c.market_type, directions=frozenset(c.allowed_directions))
    if inp.capabilities is not None and req is not None and c.mode is Mode.BROKER_DEMO:
        for m in missing_capabilities(inp.capabilities, req):
            add(_issue(PreflightCode.CAPABILITY_MISSING, B, f"The broker account lacks: {m}.",
                       "Choose another account or strategy."))

    review_specs: list[InstrumentSpec] = []
    for sym in c.allowed_instruments:
        s = inp.specs.get(sym)
        if s is None:
            add(_issue(PreflightCode.INSTRUMENT_UNRESOLVED, B, f"{sym} is not available on this account.",
                       "Remove it or choose another account.", instrument=sym))
            continue
        review_specs.append(s)
        if c.market_type is MarketType.CRYPTO_SPOT and Direction.SHORT in c.allowed_directions:
            add(_issue(PreflightCode.DIRECTION_NOT_SUPPORTED, B, "Crypto spot is long-only.", "Allow LONG only.",
                       instrument=sym))
        if req is not None:
            for m in missing_instrument_capabilities(s, req, inp.capabilities):
                add(_issue(PreflightCode.INSTRUMENT_CAPABILITY_MISSING, B, f"{sym}: {m}.",
                           "Choose another instrument or direction.", instrument=sym))
        if not s.schedule.always_open and to_iana(s.schedule.timezone) is None:
            add(_issue(PreflightCode.SCHEDULE_UNMAPPABLE, B, f"{sym}: the broker schedule timezone cannot be mapped.",
                       "This instrument cannot be traded safely.", instrument=sym))

    # timing / market status
    market_status = MarketStatus.UNKNOWN
    next_open = next_close = flatten = None
    deadline = inp.now + timedelta(hours=c.duration_hours)
    if review_specs:
        cal = ScheduleCalendar(review_specs[0].schedule, review_specs[0].trading_availability)
        hours = cal.market_hours(inp.now)
        market_status, next_open, next_close = hours.status, hours.next_open, hours.next_close
        if market_status is not MarketStatus.OPEN:
            add(_issue(PreflightCode.MARKET_CLOSED, I, f"The market is {market_status} now"
                       + (f"; it reopens {next_open.isoformat()}" if next_open else "") + ".",
                       "The session timer runs anyway; entries wait for the market."))
        if c.schedule is not None or not c.schedule_required():
            try:
                pol = DefaultSessionTimingPolicy(started_at=inp.now, duration_hours=c.duration_hours,
                                                 schedule=c.schedule, calendar=cal,
                                                 daily_flatten_enforced=c.daily_flatten_enforced())
                snap = pol.snapshot(inp.now)
                flatten = snap.daily_flatten_at
                if snap.next_entry_window_start is None:
                    add(_issue(PreflightCode.NO_ENTRY_WINDOW_BEFORE_DEADLINE, W,
                               "No entry window opens before the session deadline; the session can only stay flat.",
                               "Extend the runtime or start during market hours."))
            except ValueError:
                pass

    # minimum-trade check (spec section 10 "$10 handling")
    margin_min: Money | None = None
    est_costs: Money | None = None
    if c.risk is not None and c.maximum_session_loss is not None and review_specs:
        s = review_specs[0]
        q = inp.quotes.get(s.broker_instrument_id)
        if q is None:
            add(_issue(PreflightCode.QUOTE_STALE, W, f"No live quote for {s.canonical_symbol} yet.",
                       "Wait for prices; the minimum-trade check runs again at Start."))
        else:
            conv = QuoteCurrencyConverter(
                pairs={x.broker_instrument_id: (x.base_currency, x.quote_currency) for x in inp.specs.values()},
                quote_lookup=inp.quotes.get, now=lambda: inp.now, max_age=timedelta(days=3))
            direction = c.allowed_directions[0]
            dist = (s.pip_size * 10) if s.pip_size is not None else q.mid * Decimal("0.005")
            entry = q.entry_price(direction)
            stop = entry - dist if direction is Direction.LONG else entry + dist
            snap = inp.account_snapshot
            alloc = Money(c.initial_budget, ccy)
            free = snap.free_margin if (snap is not None and snap.free_margin is not None and snap.currency == ccy) else (
                alloc if s.margin is not None else None)
            equity = snap.equity if (snap is not None and snap.equity is not None and snap.currency == ccy) else (
                alloc if s.margin is not None else None)
            d = DefaultPositionSizer().size(SizingRequest(
                instrument=s, direction=direction, quote=q, stop_loss_price=stop, take_profit_price=None,
                account_currency=ccy, session_allocation=alloc,
                per_trade_risk_limit=Money(c.risk.max_risk_per_trade, ccy),
                remaining_session_loss_allowance=Money(c.maximum_session_loss, ccy),
                effective_leverage_cap=c.effective_leverage_cap(), current_notional_exposure=Money.zero(ccy),
                free_margin=free, margin_buffer_ratio=c.risk.margin_buffer_ratio,
                slippage_allowance_bps=c.risk.slippage_allowance_bps,
                max_notional_exposure=Money(c.risk.max_notional_exposure, ccy) if c.risk.max_notional_exposure else None,
                broker_equity=equity, min_free_margin_ratio_after_entry=c.risk.min_free_margin_ratio_after_entry,
            ), conv, RuleMarginCalculator())
            margin_min = d.margin_required
            est_costs = d.estimated_round_trip_commission
            if not d.ok:
                seen: set[PreflightCode] = set()
                for b in d.blockers:
                    code = _SIZING_TO_PREFLIGHT.get(b.code, PreflightCode.BELOW_MINIMUM_VOLUME)
                    if code in seen:
                        continue
                    seen.add(code)
                    nxt = ("At a 1x cap a small allocation cannot carry the broker minimum. For paper or demo, set an "
                           "explicit maximum effective leverage; the allocation and leverage are never raised "
                           "automatically." if code in (PreflightCode.LEVERAGE_CAP_EXCEEDED,
                                                        PreflightCode.BELOW_MINIMUM_VOLUME) else
                           "Adjust the risk settings or choose another instrument; stops are never shrunk to fit.")
                    add(_issue(code, B, f"Minimum trade on {s.canonical_symbol}: {b.message}", nxt,
                               instrument=s.canonical_symbol))
                if d.suggest_demo_mode and c.mode is not Mode.PAPER:
                    add(_issue(PreflightCode.DEMO_MODE_SUGGESTED, I, "Paper simulation lets you test without a broker minimum.",
                               "Switch to Paper mode."))

    # evidence (v1.3 section 3)
    evidence_no_trade = c.mode in (Mode.PAPER, Mode.BROKER_DEMO) and not inp.model_record_available
    if evidence_no_trade:
        add(_issue(PreflightCode.EVIDENCE_NO_TRADE_MODE, W,
                   "No validated model covers this strategy, so every entry decision will be an "
                   "'insufficient evidence' no-trade. The session still runs, manages risk and reports why it did not trade.",
                   "Use Research simulation (simulator only, clearly labelled) to exercise unvalidated hypotheses."))
    if c.mode is Mode.RESEARCH_SIMULATION:
        add(_issue(PreflightCode.RESEARCH_SIMULATION_ONLY, I,
                   "Research simulation executes an unvalidated hypothesis on the simulator only. Its results are "
                   "never evidence of a profitable strategy.", None))
    add(_issue(PreflightCode.LOSS_TRIGGER_NOT_CAP, I,
               "Maximum session loss is a trigger, not a guaranteed cap: gaps, slippage and broker rules can lose more.",
               None))

    blockers = tuple(i.code for i in issues if i.severity is B)
    flags = ReadinessFlags(operational_ready=not blockers, operational_blockers=tuple(str(b) for b in blockers),
                           model_valid=inp.model_record_available, model_validation_ref=None, live_permitted=False)
    alloc = Money(c.initial_budget, ccy)
    review = PreflightReview(
        account_currency=ccy, session_allocation=alloc, target_net_profit=Money(c.target_net_profit, ccy),
        target_ending_equity=alloc + Money(c.target_net_profit, ccy),
        maximum_session_loss=Money(c.maximum_session_loss, ccy) if c.maximum_session_loss is not None else None,
        maximum_exposure=alloc * c.effective_leverage_cap(), effective_leverage_cap=c.effective_leverage_cap(),
        estimated_round_trip_costs=est_costs,
        model_readiness=ModelReadiness.VALIDATED if inp.model_record_available else ModelReadiness.NOT_VALIDATED,
        market_status=market_status, next_market_open=next_open, next_market_close=next_close,
        daily_flatten_cutoff=flatten, margin_required_minimum_trade=margin_min,
        broker_equity=inp.account_snapshot.equity if inp.account_snapshot else None,
        broker_free_margin=inp.account_snapshot.free_margin if inp.account_snapshot else None,
        session_deadline=deadline, readiness=flags, evidence_no_trade_mode=evidence_no_trade,
        evidence_mode_note=("Insufficient-evidence no-trade mode: the session will log why it does not trade."
                            if evidence_no_trade else ""),
        loss_limit_note="Maximum session loss is a loss trigger, not a guaranteed cap.",
    )
    return PreflightResult(evaluated_at=inp.now, issues=tuple(issues), review=review)


