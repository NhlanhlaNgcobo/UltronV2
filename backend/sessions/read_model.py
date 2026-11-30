"""Dashboard read-model assembly (v1.1 section 16; v1.3 section 9).

Everything here derives from the session ledger, the execution engine's
attributed positions and the persisted session record - the same sources as
accounting - so charts, totals and statistics agree. Stale inputs are shown as
stale; zero denominators give ``None``; the mode is on every section.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from backend.accounting.performance import compute_performance
from backend.config.schema import ReadinessFlags
from backend.core.enums import (
    FigureSource,
    MarketStatus,
    MarketType,
    Mode,
    NoTradeReason,
    Ownership,
    PositionStatus,
    SessionState,
    TargetStatus,
)
from backend.core.money import Money
from backend.core.ports import NotificationLevel
from backend.core.state import entries_permitted
from backend.filters.spread_volatility import spread_in_pips
from backend.instruments.registry import lot_equivalent, pips_between
from backend.services import dto
from backend.sessions.base import ReadinessCategory, ReadinessItem, ReadinessPanel, ReadinessStatus

if TYPE_CHECKING:  # pragma: no cover
    from backend.sessions.runtime import SessionRuntime

__all__ = ["build_dashboard"]


def _item(cat: ReadinessCategory, status: ReadinessStatus, code: str, cause: str, nxt: str | None,
          now: datetime) -> ReadinessItem:
    if status is not ReadinessStatus.OK and status is not ReadinessStatus.NOT_APPLICABLE and not nxt:
        nxt = "Wait; the worker re-checks every cycle."
    return ReadinessItem(category=cat, status=status, code=code, cause=cause, next_action=nxt, as_of=now)


def build_dashboard(rt: "SessionRuntime", now: datetime) -> dto.DashboardState:  # noqa: C901 - one view
    cfg = rt.cfg
    rec = rt.record
    ccy = cfg.account_currency
    mode = cfg.mode
    assert rt.ledger is not None and rt.engine is not None
    snap = rt.ledger.snapshot(now) if rt._last_snapshot is None else rt._last_snapshot  # noqa: SLF001
    target_ev = rt.target.history[-1] if rt.target and rt.target.history else None
    acct = rt._account_snapshot  # noqa: SLF001
    zero = Money.zero(ccy)

    # -------- positions
    recs = {r.position.position_id: r for r in rt.stores.session_positions(rt.sid)}
    quality = {q.intent_id: q for q in rt.stores.execution_quality(rt.sid)}
    rows = []
    ex_by_id = {s.broker_instrument_id: s for s in rt.exec_specs.values()}
    for p in rt.engine.open_positions():
        spec = ex_by_id.get(p.instrument_id)
        q = rt.execution.last_quote(p.instrument_id)
        close = q.exit_price(p.direction) if q else None
        val = None
        if spec is not None and q is not None:
            val = rt.ledger._valuation.value_position(p, spec, q, ccy, rt.converter, now)  # noqa: SLF001
        r = recs.get(p.position_id)
        qi = None
        if r is not None and r.entry_client_order_id:
            intent = rt.stores.by_client_order_id(r.entry_client_order_id)
            qi = quality.get(intent.intent_id) if intent else None
        rows.append(dto.PositionRow(
            position_id=p.position_id, canonical_symbol=p.canonical_symbol, direction=p.direction,
            quantity=p.quantity, lot_equivalent=lot_equivalent(spec, p.quantity) if spec and spec.pip_size else None,
            entry_price=p.entry_price, executable_close_price=close, stop_loss=p.stop_loss, take_profit=p.take_profit,
            net_pnl=val.unrealized_pnl if val else zero,
            pips=pips_between(spec, p.entry_price, close, p.direction) if spec and close is not None else None,
            opened_at=p.opened_at, holding_seconds=max(0, int((now - p.opened_at).total_seconds())),
            exit_deadline=r.exit_deadline if r else None, status=p.status, ownership=p.ownership,
            entry_slippage_bps=qi.slippage_bps if qi else None, entry_slippage_pips=qi.slippage_pips if qi else None,
            entry_latency_ms=qi.latency_ms if qi else None))

    # -------- timing
    ts = rt.timing.snapshot(now) if rt.timing else None
    market_status = ts.market.status if ts else MarketStatus.UNKNOWN
    deadline = rec.deadline
    remaining = max(0, int((deadline - now).total_seconds())) if deadline else 0
    timing = dto.TimingView(
        now=now, started_at=rec.started_at, deadline=deadline, time_remaining_seconds=remaining,
        market_status=market_status, next_entry_window_start=ts.next_entry_window_start if ts else None,
        next_forced_exit=ts.next_forced_exit if ts else None, daily_flatten_at=ts.daily_flatten_at if ts else None,
        entries_blocked_reason=ts.entries_blocked_reason if ts else "timing unavailable")

    # -------- metrics
    results = rt.ledger.position_results()
    metrics = dto.PrimaryMetrics(
        session_allocation=snap.allocation, session_equity=snap.equity, net_profit=snap.net_profit,
        total_trades=snap.closed_trades, ongoing_trades=snap.open_positions, wins=snap.wins, losses=snap.losses,
        fees=snap.fees_total, financing=snap.financing_total,
        target_ending_balance=rec.target.required_ending_equity if rec.target else Money(cfg.initial_budget + cfg.target_net_profit, ccy),
        target_status=target_ev.status if target_ev else TargetStatus.NOT_REACHED,
        time_remaining_seconds=remaining, realised_pnl=snap.realised_pnl, unrealised_pnl=snap.unrealized_pnl,
        estimated_exit_costs=snap.estimated_exit_costs, settled_fees=snap.unattributed_costs, stale=snap.stale,
        stale_reasons=snap.stale_reasons, as_of=snap.as_of)

    # -------- forex risk panel
    forex = None
    if cfg.market_type is MarketType.FOREX:
        spreads = {}
        for sym in cfg.allowed_instruments:
            s = rt.specs.get(sym)
            q = rt._quotes.get(s.broker_instrument_id) if s else None  # noqa: SLF001
            sp = spread_in_pips(q, s) if (q and s) else None
            if sp is not None:
                spreads[sym] = sp
        eff = (snap.notional_exposure.amount / snap.allocation.amount) if snap.allocation.amount else None
        forex = dto.ForexRiskPanel(
            account_currency=ccy, broker_balance=acct.cash_balance if acct and acct.currency == ccy else zero,
            broker_equity=acct.equity if acct and acct.currency == ccy else None,
            broker_equity_source=acct.equity_source if acct and acct.currency == ccy else FigureSource.UNAVAILABLE,
            free_margin=acct.free_margin if acct and acct.currency == ccy else None,
            free_margin_source=acct.free_margin_source if acct and acct.currency == ccy else FigureSource.UNAVAILABLE,
            margin_used=acct.margin_used if acct and acct.currency == ccy else None,
            margin_used_source=acct.margin_used_source if acct and acct.currency == ccy else FigureSource.UNAVAILABLE,
            notional_exposure=snap.notional_exposure, effective_leverage=eff,
            effective_leverage_cap=cfg.effective_leverage_cap(), spread_pips=spreads,
            daily_flatten_at=timing.daily_flatten_at, financing_charged=snap.financing_total, as_of=now)

    # -------- readiness
    obs = rec.observed
    started = rec.controls.started
    newest = max((q.received_at for q in rt._quotes.values()), default=None)  # noqa: SLF001
    data_ok = newest is not None and now - newest <= timedelta(seconds=30)
    items = [
        _item(ReadinessCategory.CONNECTION, ReadinessStatus.OK if acct is not None else ReadinessStatus.BLOCKED,
              "OK" if acct is not None else "ACCOUNT_UNREACHABLE",
              (("simulated execution account connected" if rt.execution.account.provider.value == "SIMULATED"
                else f"{rt.execution.account.display_name} connected") if acct is not None
               else "account snapshot unavailable"),
              None if acct is not None else "Check Settings and the broker connection.", now),
        _item(ReadinessCategory.DATA, ReadinessStatus.OK if data_ok else ReadinessStatus.BLOCKED,
              "OK" if data_ok else "QUOTES_STALE",
              (f"quotes fresh ({rt.data_source_label})" if data_ok else "no fresh quotes"),
              None if data_ok else "Entries wait for fresh prices; exits are never blocked by stale data.", now),
        _item(ReadinessCategory.STRATEGY_EVIDENCE,
              ReadinessStatus.WARNING if mode is Mode.RESEARCH_SIMULATION else ReadinessStatus.BLOCKED,
              "RESEARCH_UNVALIDATED" if mode is Mode.RESEARCH_SIMULATION else "INSUFFICIENT_EVIDENCE",
              ("unvalidated research hypothesis on the simulator only" if mode is Mode.RESEARCH_SIMULATION else
               "no approved validation record: every entry is an insufficient-evidence no-trade"),
              ("Results are never evidence of profitability." if mode is Mode.RESEARCH_SIMULATION else
               "Validate a model (milestone 6) or use Research simulation to exercise the hypothesis."), now),
        _item(ReadinessCategory.RISK, ReadinessStatus.BLOCKED if snap.stale else ReadinessStatus.OK,
              "VALUATION_STALE" if snap.stale else "OK",
              ("; ".join(snap.stale_reasons) or "stale") if snap.stale else "risk limits active",
              "Waiting for fresh valuation." if snap.stale else None, now),
        _item(ReadinessCategory.MARKET_SCHEDULE,
              ReadinessStatus.OK if (ts and ts.entries_blocked_reason is None) else ReadinessStatus.WARNING,
              "OK" if (ts and ts.entries_blocked_reason is None) else "ENTRIES_WAITING",
              (ts.entries_blocked_reason or f"market {market_status}") if ts else "no schedule",
              (f"Next entry window: {ts.next_entry_window_start.isoformat()}" if ts and ts.next_entry_window_start
               else "No entry window before the deadline.") if not (ts and ts.entries_blocked_reason is None) else None,
              now),
        _item(ReadinessCategory.CALENDAR, ReadinessStatus.NOT_APPLICABLE, "NOT_REQUIRED",
              "the selected strategy does not require an economic calendar (no licensed calendar is configured)",
              None, now),
        _item(ReadinessCategory.RECONCILIATION,
              ReadinessStatus.OK if obs is not None and not obs.unknown_ownership_records and not rt.engine.unresolved_count()
              else (ReadinessStatus.BLOCKED if started else ReadinessStatus.UNKNOWN),
              "OK" if obs is not None and not obs.unknown_ownership_records and not rt.engine.unresolved_count()
              else "RECONCILIATION_PENDING",
              (f"last reconciled {rec.last_reconciled_at.strftime('%H:%M:%S')} UTC" if rec.last_reconciled_at
               else "not reconciled yet"),
              None if obs is not None and not obs.unknown_ownership_records and not rt.engine.unresolved_count()
              else "Entries resume only after broker state matches local records.", now),
    ]
    allowed = entries_permitted(rec.state, controls=rec.controls) and not any(
        i.status in (ReadinessStatus.BLOCKED, ReadinessStatus.UNKNOWN) for i in items)
    readiness = ReadinessPanel(items=tuple(items), entries_allowed=allowed, as_of=now)
    flags = ReadinessFlags(operational_ready=allowed, operational_blockers=tuple(
        i.code for i in items if i.status in (ReadinessStatus.BLOCKED, ReadinessStatus.UNKNOWN)),
        model_valid=False, model_validation_ref=None, live_permitted=False)

    # -------- performance
    pf = compute_performance(results, snap.allocation)
    perf = dto.PerformanceStats(
        mode=mode, currency=ccy, as_of=now, stale=snap.stale, sample_size=pf.sample_size, wins=pf.wins,
        losses=pf.losses, win_rate=pf.win_rate, net_expectancy=pf.net_expectancy, average_win=pf.average_win,
        average_loss=pf.average_loss, profit_factor=pf.profit_factor, max_drawdown=pf.max_drawdown,
        max_drawdown_fraction=pf.max_drawdown_fraction, net_pnl=pf.net_pnl)

    # -------- banners
    banners: list[dto.Banner] = []
    st = rec.state

    def ban(kind: dto.BannerKind, level: NotificationLevel, msg: str) -> None:
        banners.append(dto.Banner(kind=kind, level=level, message=msg))

    if mode is Mode.RESEARCH_SIMULATION:
        ban(dto.BannerKind.RESEARCH_SIMULATION, NotificationLevel.WARNING,
            "Research simulation: an unvalidated hypothesis trading on the simulator only. Not evidence of profit.")
    else:
        ban(dto.BannerKind.INSUFFICIENT_EVIDENCE, NotificationLevel.INFO,
            "No validated model: entries are logged as insufficient-evidence no-trades.")
    if st is SessionState.EXIT_PENDING:
        ban(dto.BannerKind.EXIT_PENDING, NotificationLevel.CRITICAL,
            "An exit has not been confirmed. Retries continue; the account is NOT reported flat.")
    if st is SessionState.STOPPING:
        ban(dto.BannerKind.STOPPING, NotificationLevel.WARNING, f"Stopping: {rec.controls.stop_requested}.")
    if st is SessionState.RECONCILING:
        ban(dto.BannerKind.RECONCILING, NotificationLevel.INFO, "Comparing broker state with local records.")
    if st is SessionState.BLOCKED:
        ban(dto.BannerKind.BLOCKED, NotificationLevel.WARNING, "Entries blocked: " + (", ".join(rec.blockers) or
                                                                                     "see readiness"))
    if st is SessionState.PAUSED_ENTRIES:
        ban(dto.BannerKind.PAUSED_ENTRIES, NotificationLevel.INFO, "New entries paused; exits and stops continue.")
    if rec.controls.emergency:
        ban(dto.BannerKind.EMERGENCY_STOP, NotificationLevel.CRITICAL, "Emergency stop: flattening at highest priority.")
    if rec.controls.stop_requested is not None and str(rec.controls.stop_requested) == "PROTECTION_FAILURE":
        ban(dto.BannerKind.PROTECTION_FAILURE, NotificationLevel.CRITICAL, "A protective stop failed to attach.")
    if snap.stale:
        ban(dto.BannerKind.STALE_DATA, NotificationLevel.WARNING, "Figures are stale: " + "; ".join(snap.stale_reasons))
    ban(dto.BannerKind.LOSS_TRIGGER_NOT_CAP, NotificationLevel.INFO,
        "Maximum session loss is a trigger, not a guaranteed cap.")

    # -------- screen
    if st is SessionState.COMPLETED:
        screen = dto.ScreenState.COMPLETED
    elif st is SessionState.EXIT_PENDING:
        screen = dto.ScreenState.EXIT_PENDING
    elif st is SessionState.BLOCKED:
        screen = dto.ScreenState.BLOCKED
    elif snap.stale or not data_ok:
        screen = dto.ScreenState.STALE
    elif not rows and snap.closed_trades == 0:
        screen = dto.ScreenState.EMPTY
    else:
        screen = dto.ScreenState.NORMAL

    c = rec.controls
    controls = dto.ControlsView(
        started=c.started, entries_paused=c.entries_paused, stop_requested=c.stop_requested,
        stop_requested_at=c.stop_requested_at, emergency=c.emergency,
        can_pause=c.stop_requested is None and not c.entries_paused and st is not SessionState.COMPLETED,
        can_resume=c.stop_requested is None and c.entries_paused,
        can_stop=c.stop_requested is None and st is not SessionState.COMPLETED,
        can_emergency_stop=st is not SessionState.COMPLETED and not c.emergency)
    exposure = dto.ExposureView(
        as_of=obs.as_of if obs else None, stale=obs.stale if obs else True,
        owned_open_positions=obs.owned_open_positions if obs else len(rows),
        executable_entry_orders=obs.executable_entry_orders if obs else 0,
        unresolved_order_outcomes=rt.engine.unresolved_count(),
        unknown_ownership_records=obs.unknown_ownership_records if obs else 0,
        fully_flat=bool(obs and obs.fully_flat) if hasattr(obs, "fully_flat") else (obs is not None and not rows),
        residual_exposure=())
    header = dto.HeaderBadges(market_type=cfg.market_type, trading_style=cfg.trading_style, provider=cfg.provider,
                              broker_name=rt.broker_name, mode=mode, environment=rt.execution.account.environment,
                              market_status=market_status)
    freshness = dto.FreshnessView(as_of=now, newest_quote_received_at=newest, oldest_input_at=snap.valuation_as_of,
                                  stale=snap.stale or not data_ok, stale_reasons=snap.stale_reasons,
                                  clock_status=str(rt._clock_health.status) if rt._clock_health else "UNKNOWN")  # noqa: SLF001
    notes = tuple(dto.NotificationView(notification_id=nid, level=n.level, title=n.title, message=n.message,
                                       created_at=n.created_at, session_id=n.session_id, code=n.code)
                  for nid, n in rt.stores.notifications(rt.sid, limit=20))
    series = rt.stores.equity_series(rt.sid)
    step = max(1, len(series) // 300)
    eq = tuple(dto.EquityPoint(at=s.as_of, session_equity=s.equity, stale=s.stale) for s in series[::step])
    outcome = None
    if rec.report is not None:
        r = rec.report
        outcome = dto.OutcomeView(outcome=r.outcome, final_equity=r.final_equity,
                                  required_ending_equity=r.required_ending_equity, amended=bool(r.amendments),
                                  amendment_notes=tuple(f"{a.amendment.reason}: {a.previous_outcome} -> {a.new_outcome}"
                                                        for a in r.amendments),
                                  residual_exposure_disclosure=None)
    decisions = tuple(rt.stores.recent_decisions(rt.sid, limit=50))
    return dto.DashboardState(
        session_id=rt.sid, state=st, screen=screen, mode=mode, research_simulation=mode is Mode.RESEARCH_SIMULATION,
        controls=controls, exposure=exposure, header=header, metrics=metrics, forex_risk=forex, positions=tuple(rows),
        timing=timing, readiness=readiness, readiness_flags=flags, decisions=decisions, performance=perf,
        freshness=freshness, banners=tuple(banners), notifications=notes, equity_series=eq, outcome=outcome, as_of=now)


_ = (Decimal, NoTradeReason, Ownership, PositionStatus)
