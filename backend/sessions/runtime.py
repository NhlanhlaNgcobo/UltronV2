"""Session runtime - the worker-side engine for one started session (WP-D).

One :class:`SessionRuntime` per session, owned by the supervised worker
process (never the browser). Each :meth:`cycle`:

0. applies pending control commands under the fence;
1. ingests quotes (history, quality monitor, the per-session simulator);
2. runs **protective checks first, independent of any probability** (T24):
   broker SL/TP, max holding, daily flatten / weekly close, deadline, max
   loss, margin protection, protection-verification failure, emergency;
3. marks to market and evaluates the target (latch before exits; S9/T25);
4. if entries are permitted, runs the decision cycle per instrument and
   writes a :class:`DecisionRecord` (a no-trade is a valid outcome);
5. dispatches the outbox (EMERGENCY > PROTECTIVE > ENTRY);
6. drives state transitions (STOPPING -> RECONCILING -> COMPLETED only when
   verified flat; EXIT_PENDING while exits are not confirmed);
7. publishes the dashboard read model and a heartbeat.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from backend.accounting.base import SessionReport, classify_outcome
from backend.accounting.forex import ForexValuation
from backend.accounting.ledger import InMemorySessionLedger
from backend.accounting.performance import compute_performance
from backend.accounting.spot import SpotValuation
from backend.accounting.target_monitor import TargetMonitor, freeze_target
from backend.brokers.base import (
    BrokerAccountSession,
    ExecutionEvent,
    InstrumentSpec,
    OrderRequest,
    ProtectionSpec,
    Quote,
    netting_entry_permitted,
)
from backend.brokers.paper.simulator import PaperSimulator
from backend.calendars.base import UnavailableEventCalendar
from backend.calendars.session_timing import DefaultSessionTimingPolicy
from backend.calendars.trading_calendar import ScheduleCalendar
from backend.config.schema import ReadinessFlags, SessionConfig, classify_running_change, config_hash
from backend.core.enums import (
    BrokerEnvironment,
    DecisionOutcome,
    Direction,
    ExitReason,
    FigureSource,
    MarketStatus,
    MarketType,
    Mode,
    NoTradeReason,
    OrderIntent,
    OrderType,
    Ownership,
    PositionStatus,
    SessionEndReason,
    SessionOutcome,
    SessionState,
    TargetStatus,
)
from backend.core.errors import LeaseLostError
from backend.core.freshness import ClockHealth, ClockHealthStatus, quote_freshness_gate
from backend.core.gates import GateDecision, combine_gates
from backend.core.lease import LeaseGrant, execution_lease_scope
from backend.core.money import Money
from backend.core.ports import AuditCategory, AuditEvent, Notification, NotificationLevel
from backend.core.state import (
    ObservedExposure,
    SessionControls,
    completion_blockers,
    entries_permitted,
    transition_refusal,
)
from backend.data.history import QuoteHistory, QuoteQualityMonitor
from backend.execution.base import CommandPriority, ReconcileReason, ReservationRefusal
from backend.execution.engine import ExecutionEngine
from backend.filters.spread_volatility import spread_gate, spread_in_pips, volatility_gate
from backend.instruments.registry import lot_equivalent
from backend.persistence.ports import CommandState, ControlCommandRecord, SessionRecord, WorkerCommandKind
from backend.persistence.sqlite_store import SqliteStores
from backend.risk.base import SizingRequest
from backend.risk.currency_conversion import QuoteCurrencyConverter
from backend.risk.margin import RuleMarginCalculator
from backend.risk.sizing import DefaultPositionSizer
from backend.services import dto
from backend.sessions.base import (
    READINESS_CATEGORIES,
    DecisionRecord,
    ReadinessCategory,
    ReadinessItem,
    ReadinessPanel,
    ReadinessStatus,
    gate_code_to_reason,
)
from backend.strategies.base import session_strategy_key
from backend.strategies.baselines import spec_for_version, strategy_for
from backend.validation.base import NoValidatedModels, evidence_gate

__all__ = ["SessionRuntime", "SYSTEM_ACTOR"]

SYSTEM_ACTOR = "engine"
_CONVERSION_SYMBOLS = ("EURUSD", "USDZAR", "USDJPY", "GBPUSD")


def _audit(action: str, session_id: str, now: datetime, actor: str = SYSTEM_ACTOR,
           category: AuditCategory = AuditCategory.SESSION_STATE, **details: object) -> AuditEvent:
    return AuditEvent(category=category, action=action, occurred_at=now, session_id=session_id, actor=actor,
                      details={k: str(v) for k, v in details.items()})


class SessionRuntime:
    def __init__(
        self,
        *,
        record: SessionRecord,
        stores: SqliteStores,
        market: BrokerAccountSession,
        execution: BrokerAccountSession,
        clock: Callable[[], datetime],
        worker_id: str,
        broker_name: str | None = None,
        data_source_label: str = "",
    ) -> None:
        self.record = record
        self.stores = stores
        self.market = market
        self.execution = execution
        self.clock = clock
        self.worker_id = worker_id
        self.broker_name = broker_name
        self.data_source_label = data_source_label
        self.cfg: SessionConfig = record.config
        self.sid = record.session_id
        self.fence: LeaseGrant | None = None
        self.specs: dict[str, InstrumentSpec] = {}  # canonical -> market-side spec
        self.exec_specs: dict[str, InstrumentSpec] = {}  # canonical -> execution-side spec
        self.history = QuoteHistory()
        self.quality = QuoteQualityMonitor()
        self._quotes: dict[str, Quote] = {}  # market instrument id -> quote
        self._last_decision_at: dict[str, datetime] = {}
        self._last_logged_codes: dict[str, tuple[str, datetime]] = {}
        self._entries_this_hour: list[datetime] = []
        self._last_exit_at: datetime | None = None
        self._clock_health: ClockHealth | None = None
        self.engine: ExecutionEngine | None = None
        self.ledger: InMemorySessionLedger | None = None
        self.target: TargetMonitor | None = None
        self.timing: DefaultSessionTimingPolicy | None = None
        self.strategy = None
        self.calendar = UnavailableEventCalendar()
        self._account_snapshot = None
        self._last_snapshot = None
        self._exit_pending_since: datetime | None = None
        self._last_reconcile: datetime | None = None
        self._last_series_at: datetime | None = None
        self._needs_reconcile = False

    # ================================================================ setup
    @property
    def scope(self) -> str:
        acct = self.execution.account
        return execution_lease_scope(acct.provider, acct.environment, acct.account_id)

    async def _load_specs(self) -> None:
        wanted = list(dict.fromkeys(list(self.cfg.allowed_instruments) + list(_CONVERSION_SYMBOLS)))
        self.specs = await self.market.resolve_instruments(wanted)
        self.exec_specs = await self.execution.resolve_instruments(wanted)
        await self.market.subscribe_quotes([s.broker_instrument_id for s in self.specs.values()])

    def _build(self, now: datetime) -> None:
        cfg = self.cfg
        key = session_strategy_key(cfg)
        spec = spec_for_version(cfg.strategy_version or "", cfg.trading_style)
        self.research_spec = spec
        self.strategy = strategy_for(spec.spec_id, key) if spec is not None else None
        valuation = SpotValuation() if cfg.market_type is MarketType.CRYPTO_SPOT else ForexValuation()
        ex_by_id = {s.broker_instrument_id: s for s in self.exec_specs.values()}
        conv = QuoteCurrencyConverter(
            pairs={s.broker_instrument_id: (s.base_currency, s.quote_currency) for s in self.exec_specs.values()},
            quote_lookup=self.execution.last_quote, now=self.clock,
            max_age=timedelta(milliseconds=cfg.execution.max_conversion_rate_age_ms if cfg.execution else 5000))
        self.converter = conv
        assert self.record.target is not None
        self.ledger = InMemorySessionLedger(target=self.record.target, instruments=ex_by_id, valuation=valuation,
                                            converter=conv, clock=self.clock)
        for kind, obj in self.stores.ledger_rows(self.sid):  # replay the append-only ledger
            if kind == "deal":
                self.ledger.record_deal(obj)
            elif kind == "cost":
                self.ledger.record_cost(obj)
            else:
                self.ledger.record_amendment(obj)
        self.target = TargetMonitor(self.record.target, triggered=self.record.target_triggered)
        first = self.specs.get(cfg.allowed_instruments[0])
        cal = ScheduleCalendar(first.schedule, first.trading_availability) if first else None
        assert self.record.started_at is not None
        self.timing = DefaultSessionTimingPolicy(
            started_at=self.record.started_at, duration_hours=cfg.duration_hours, schedule=cfg.schedule,
            calendar=cal, daily_flatten_enforced=cfg.daily_flatten_enforced()) if cal else None
        acct = self.execution.account
        self.engine = ExecutionEngine(
            session_id=self.sid, mode=cfg.mode, provider=acct.provider, environment=acct.environment,
            handle=self.execution, stores=self.stores, ledger=self.ledger, strategy_key=key,
            account_currency=cfg.account_currency, clock=self.clock,
            exit_retry_initial=timedelta(seconds=cfg.execution.exit_retry_initial_seconds if cfg.execution else 2),
            exit_retry_max=timedelta(seconds=cfg.execution.exit_retry_max_seconds if cfg.execution else 60),
            max_holding=timedelta(minutes=cfg.execution.max_holding_minutes if cfg.execution else 15),
            pre_dispatch_guard=self._pre_dispatch_guard)
        self.engine.fence = self.fence
        if callable(getattr(self.execution, "on_market_quote", None)):  # the per-session simulator (or a wrapper)
            self.execution.set_event_handler(self._on_exec_event)  # type: ignore[attr-defined]

    async def _on_exec_event(self, ev: object) -> None:
        if isinstance(ev, ExecutionEvent) and self.engine is not None:
            await self.engine.on_event(ev)

    async def on_broker_event(self, ev: object) -> None:
        """Entry point for the event router (BROKER_DEMO execution events)."""
        await self._on_exec_event(ev)

    # ======================================================= lease / state
    def acquire_lease(self, now: datetime) -> bool:
        ttl = timedelta(seconds=self.cfg.execution.lease_ttl_seconds if self.cfg.execution else 30)
        grant = self.stores.acquire(self.scope, self.worker_id, ttl, now)
        if grant is None:
            return False
        self.fence = grant
        if self.engine is not None:
            self.engine.fence = grant
        return True

    def renew_lease(self, now: datetime) -> None:
        assert self.fence is not None
        ttl = timedelta(seconds=self.cfg.execution.lease_ttl_seconds if self.cfg.execution else 30)
        if now >= self.fence.expires_at - ttl * 2 / 3:
            new = self.stores.renew(self.fence, ttl, now)
            if new is None:
                # Lease lapsed (e.g. a long stall). Re-acquire only if nobody else
                # holds it; the new token fences any in-flight work of the old one,
                # and the session reconciles before any further entry.
                new = self.stores.acquire(self.scope, self.worker_id, ttl, now)
                if new is None:
                    raise LeaseLostError("another worker owns this execution account; this worker stops dispatching")
                self._needs_reconcile = True
            self.fence = new
            if self.engine is not None:
                self.engine.fence = new

    def _save(self, now: datetime, audit: tuple[AuditEvent, ...] = (), **changes: object) -> None:
        assert self.fence is not None
        new = dataclasses.replace(self.record, **changes)
        self.record = self.stores.save_state(new, self.fence, self.record.version, now, audit)

    def _transition(self, new: SessionState, now: datetime, why: str, *, controls: SessionControls | None = None,
                    observed: ObservedExposure | None = None, **changes: object) -> bool:
        controls = controls or self.record.controls
        observed = observed if observed is not None else self.record.observed
        if self.record.state is new and controls == self.record.controls and not changes:
            return True
        if self.record.state is not new:
            refusal = transition_refusal(self.record.state, new, controls=controls, observed=observed)
            if refusal is not None:
                return False
        self._save(now, (_audit("STATE", self.sid, now, frm=self.record.state, to=new, why=why),),
                   state=new, controls=controls, observed=observed, **changes)
        return True

    def _latch(self, reason: SessionEndReason, now: datetime, *, emergency: bool = False) -> None:
        c = self.record.controls
        if c.stop_requested is not None:
            if emergency and not c.emergency:
                self._save(now, (_audit("EMERGENCY_ESCALATED", self.sid, now),),
                           controls=dataclasses.replace(c, emergency=True))
            return
        new_c = dataclasses.replace(c, stop_requested=reason, stop_requested_at=now, emergency=emergency or c.emergency)
        changes: dict[str, object] = {}
        if reason is SessionEndReason.TARGET_TRIGGERED:
            changes["target_triggered"] = True
        if self.record.state in (SessionState.RUNNING, SessionState.PAUSED_ENTRIES, SessionState.BLOCKED,
                                 SessionState.RECONCILING, SessionState.EXIT_PENDING):
            self._transition(SessionState.STOPPING, now, f"latch {reason}", controls=new_c, **changes)
        else:
            self._save(now, (_audit("LATCH", self.sid, now, reason=reason),), controls=new_c, **changes)
        level = NotificationLevel.CRITICAL if emergency else NotificationLevel.WARNING
        self.stores.notify(Notification(level=level, title=f"Session stopping: {reason}",
                                        message=f"New entries are blocked and owned positions are being closed ({reason}).",
                                        created_at=now, session_id=self.sid, code=str(reason)))

    # =============================================================== start
    async def start(self, now: datetime) -> None:
        """READY -> (latch started, freeze) -> RECONCILING -> RUNNING."""
        cfg = self.cfg
        await self._load_specs()
        ccy = cfg.account_currency
        target = freeze_target(session_id=self.sid, currency=ccy, allocation=Money(cfg.initial_budget, ccy),
                               target_net_profit=Money(cfg.target_net_profit, ccy),
                               maximum_session_loss=Money(cfg.maximum_session_loss or cfg.initial_budget, ccy),
                               frozen_at=now)
        spec = spec_for_version(cfg.strategy_version or "", cfg.trading_style)
        if not self.acquire_lease(now):
            raise LeaseLostError("execution account is owned by another worker")
        controls = dataclasses.replace(self.record.controls, started=True)
        first = self.specs.get(cfg.allowed_instruments[0])
        plan = None
        if first is not None:
            pol = DefaultSessionTimingPolicy(started_at=now, duration_hours=cfg.duration_hours, schedule=cfg.schedule,
                                             calendar=ScheduleCalendar(first.schedule, first.trading_availability),
                                             daily_flatten_enforced=cfg.daily_flatten_enforced())
            plan = pol.plan(self.sid, 1, now)
        self._transition(
            SessionState.RECONCILING, now, "start", controls=controls, config_hash=config_hash(cfg), started_at=now,
            deadline=now + timedelta(hours=cfg.duration_hours), target=target, timing_plan=plan,
            resolved_instruments={k: v.broker_instrument_id for k, v in self.specs.items()},
            research_spec_hash=spec.content_hash() if spec else None, model_validation_record_id=None,
            account_broker_name=self.broker_name, execution_account_id=self.execution.account.account_id)
        self._build(now)
        await self._reconcile(ReconcileReason.STARTUP, now)

    async def resume(self, now: datetime) -> None:
        """Crash/restart recovery: lease -> rebuild -> RECONCILING -> resume."""
        await self._load_specs()
        if not self.acquire_lease(now):
            raise LeaseLostError("execution account is owned by another worker")
        spec = spec_for_version(self.cfg.strategy_version or "", self.cfg.trading_style)
        self._build(now)
        if self.record.research_spec_hash and spec is not None and spec.content_hash() != self.record.research_spec_hash:
            self._save(now, (_audit("SPEC_CHANGED", self.sid, now),), blockers=("SPEC_CHANGED",))
        assert self.engine is not None
        self.engine.replay_unapplied()
        if self.record.state not in (SessionState.RECONCILING, SessionState.STOPPING, SessionState.EXIT_PENDING):
            self._transition(SessionState.RECONCILING, now, "restart")
        await self._reconcile(ReconcileReason.OWNERSHIP_CHANGE, now)

    async def _reconcile(self, reason: ReconcileReason, now: datetime) -> None:
        assert self.engine is not None and self.fence is not None
        result = await self.engine.reconcile(reason, self.fence, now, self.record.started_at)
        self._last_reconcile = now
        blockers = tuple(b for b in self.record.blockers if b == "SPEC_CHANGED")
        if result.observed.unknown_ownership_records:
            blockers += ("UNKNOWN_OWNERSHIP",)
        self._save(now, (_audit("RECONCILED", self.sid, now, category=AuditCategory.RECONCILIATION,
                                reason=reason, resolved=len(result.resolved_intents),
                                discrepancies=";".join(result.discrepancies)),),
                   observed=result.observed, last_reconciled_at=now, blockers=blockers)
        if self.record.state is SessionState.RECONCILING:
            self._after_reconcile(now, result.entries_may_resume and not blockers)

    def _after_reconcile(self, now: datetime, clean: bool) -> None:
        c = self.record.controls
        if c.stop_requested is not None:
            if completion_blockers(self.record.observed):
                self._transition(SessionState.STOPPING, now, "latched; exposure remains")
            else:
                self._complete(now)
            return
        if not clean:
            self._transition(SessionState.BLOCKED, now, "reconciliation incomplete or ownership unknown")
            return
        self._transition(SessionState.PAUSED_ENTRIES if c.entries_paused else SessionState.RUNNING, now, "reconciled")

    def _complete(self, now: datetime) -> None:
        assert self.ledger is not None and self.target is not None
        snap = self.ledger.snapshot(now)
        ev = self.target.check(snap)
        reason = self.record.controls.stop_requested or SessionEndReason.USER_STOPPED
        if ev.evaluation.status is TargetStatus.UNRESOLVED:
            return  # never classify from unresolved results
        outcome = classify_outcome(reason, ev.evaluation, target_triggered=self.record.target_triggered)
        report = SessionReport(session_id=self.sid, stop_reason=reason, target_triggered=self.record.target_triggered,
                               outcome=outcome, final_equity=snap.realised_equity,
                               required_ending_equity=self.record.target.required_ending_equity,  # type: ignore[union-attr]
                               completed_at=now, residual_dust_value=snap.residual_dust_value)
        if self._transition(SessionState.COMPLETED, now, f"verified flat: {outcome}", outcome=outcome, report=report,
                            ended_at=now):
            self.stores.notify(Notification(level=NotificationLevel.INFO, title=f"Session completed: {outcome}",
                                            message=f"Final realised equity {snap.realised_equity}.", created_at=now,
                                            session_id=self.sid, code=str(outcome)))

    # ============================================================= commands
    def apply_command(self, cmd: ControlCommandRecord, now: datetime) -> tuple[CommandState, str | None, str | None]:
        c = self.record.controls
        k = cmd.kind
        if k is WorkerCommandKind.PAUSE_ENTRIES:
            if c.stop_requested is not None:
                return CommandState.REFUSED, None, "SESSION_STOPPING"
            new_c = dataclasses.replace(c, entries_paused=True)
            if self.record.state is SessionState.RUNNING:
                self._transition(SessionState.PAUSED_ENTRIES, now, "user pause", controls=new_c)
            else:
                self._save(now, (_audit("PAUSE", self.sid, now, actor=cmd.actor),), controls=new_c)
            return CommandState.APPLIED, None, None
        if k is WorkerCommandKind.RESUME_ENTRIES:
            if c.stop_requested is not None:
                return CommandState.REFUSED, None, "SESSION_STOPPING"
            new_c = dataclasses.replace(c, entries_paused=False)
            if self.record.state is SessionState.PAUSED_ENTRIES:
                self._transition(SessionState.RECONCILING, now, "user resume (reconcile first)", controls=new_c)
            else:
                self._save(now, (_audit("RESUME", self.sid, now, actor=cmd.actor),), controls=new_c)
            return CommandState.APPLIED, None, None
        if k is WorkerCommandKind.STOP_AND_FLATTEN:
            self._latch(SessionEndReason.USER_STOPPED, now)
            return CommandState.APPLIED, None, None
        if k is WorkerCommandKind.EMERGENCY_STOP:
            self._latch(SessionEndReason.EMERGENCY_STOP, now, emergency=True)
            return CommandState.APPLIED, None, None
        if k is WorkerCommandKind.TIGHTEN_CONFIG:
            try:
                changes = json.loads(cmd.payload_json or "{}")
                new_cfg, _diff = self.cfg.with_changes(**changes)
            except Exception as exc:  # noqa: BLE001
                return CommandState.REFUSED, None, f"INVALID:{exc}"[:200]
            rc = classify_running_change(self.cfg, new_cfg)
            if not getattr(rc, "allowed", False):
                return CommandState.REFUSED, None, "LOOSENING_REFUSED"
            self.cfg = new_cfg
            self._save(now, (_audit("TIGHTENED", self.sid, now, category=AuditCategory.CONFIG, actor=cmd.actor,
                                    changes=cmd.payload_json),), config=new_cfg, config_hash=config_hash(new_cfg))
            return CommandState.APPLIED, None, None
        return CommandState.REFUSED, None, "UNSUPPORTED"

    # ================================================================ cycle
    async def cycle(self, now: datetime) -> None:
        if self.record.state is SessionState.COMPLETED:
            return
        assert self.engine is not None and self.ledger is not None and self.target is not None
        self.renew_lease(now)
        if self._needs_reconcile:
            self._needs_reconcile = False
            if self.record.state in (SessionState.RUNNING, SessionState.PAUSED_ENTRIES, SessionState.BLOCKED):
                self._transition(SessionState.RECONCILING, now, "lease re-acquired")
            try:
                await self._reconcile(ReconcileReason.OWNERSHIP_CHANGE, now)
            except Exception:  # noqa: BLE001 - stays RECONCILING; retried next cycle
                self._needs_reconcile = True
        for cmd in self.stores.pending_commands(self.sid):
            state, result, err = self.apply_command(cmd, now)
            self.stores.mark_command(cmd.command_id, state, result, err, now)
        await self._ingest_quotes(now)
        try:
            self._account_snapshot = await self.execution.account_snapshot()
        except Exception:  # noqa: BLE001 - shown as stale broker figures
            self._account_snapshot = None
        snap = self._mark_to_market(now)
        await self._protective(now, snap)
        snap = self._mark_to_market(now)
        check = self.target.check(snap)
        if self.record.state not in (SessionState.STOPPING, SessionState.EXIT_PENDING):
            if check.latch_target:
                self._latch(SessionEndReason.TARGET_TRIGGERED, now)
            elif check.max_loss_breached:
                self._latch(SessionEndReason.MAX_LOSS_REACHED, now)
            elif self.record.deadline is not None and now >= self.record.deadline:
                self._latch(SessionEndReason.DEADLINE_REACHED, now)
        if self.record.controls.stop_requested is not None:
            pr = CommandPriority.EMERGENCY if self.record.controls.emergency else CommandPriority.PROTECTIVE
            self.engine.cancel_entry_orders(self.fence, now)  # type: ignore[arg-type]
            self.engine.flatten_all(_exit_reason(self.record.controls.stop_requested), pr, self.fence, now)  # type: ignore[arg-type]
        elif entries_permitted(self.record.state, controls=self.record.controls) and not check.block_entries:
            await self._decide(now, snap)
        await self.engine.dispatch(self.fence, now)  # type: ignore[arg-type]
        failures = await self.engine.verify_protection(now, timedelta(
            seconds=self.cfg.execution.protection_verify_timeout_seconds if self.cfg.execution else 10))
        if failures:
            self._latch(SessionEndReason.PROTECTION_FAILURE, now, emergency=True)
            self.engine.flatten_all(ExitReason.PROTECTION_FAILURE, CommandPriority.EMERGENCY, self.fence, now)  # type: ignore[arg-type]
            await self.engine.dispatch(self.fence, now)  # type: ignore[arg-type]
        await self._drive_states(now)
        snap = self._mark_to_market(now)
        self._last_snapshot = snap
        if self._last_series_at is None or now - self._last_series_at >= timedelta(seconds=30) or (
                self.record.state is SessionState.COMPLETED):
            self._last_series_at = now
            self.stores.record_equity_snapshot(self.sid, snap)
            if self._account_snapshot is not None:
                self.stores.record_account_snapshot(self.sid, self._account_snapshot)
        self.publish(now)

    async def _ingest_quotes(self, now: datetime) -> None:
        tick = getattr(self.market, "tick", None)
        if callable(tick):
            await tick(now)
        for sym, spec in self.specs.items():
            q = self.market.last_quote(spec.broker_instrument_id)
            if q is None:
                continue
            prev = self._quotes.get(spec.broker_instrument_id)
            if prev is not None and prev.time == q.time and prev.bid == q.bid and prev.ask == q.ask:
                continue
            self._quotes[spec.broker_instrument_id] = q
            self.history.append(sym, q)
            self.quality.observe(sym, q)
            feed = getattr(self.execution, "on_market_quote", None)
            if callable(feed):
                await feed(sym, q)
        offset = 0  # local quotes: receive==event for synthetic/paper; brokers update this via server time
        if self._quotes:
            newest = max(self._quotes.values(), key=lambda x: x.received_at)
            offset = int((newest.received_at - newest.time).total_seconds() * 1000)
        self._clock_health = ClockHealth.evaluate(offset, now, self._freshness())

    def _freshness(self):
        pol = self.cfg.execution.freshness_policy() if self.cfg.execution else None
        spec = getattr(self, "research_spec", None)
        if pol is not None and spec is not None:
            pol = pol.stricter(spec.data_freshness)
        return pol or spec.data_freshness  # type: ignore[union-attr]

    def _mark_to_market(self, now: datetime):
        assert self.engine is not None and self.ledger is not None
        vals = []
        model = self.ledger._valuation  # noqa: SLF001
        ex_by_id = {s.broker_instrument_id: s for s in self.exec_specs.values()}
        max_age = timedelta(milliseconds=self.cfg.execution.max_quote_age_ms if self.cfg.execution else 2000)
        extra: list[str] = []
        for p in self.engine.open_positions():
            spec = ex_by_id.get(p.instrument_id)
            q = self.execution.last_quote(p.instrument_id)
            if spec is None or q is None:
                continue
            v = model.value_position(p, spec, q, self.cfg.account_currency, self.converter, now)
            if now - q.received_at > max_age and v.stale_reason is None:
                v = dataclasses.replace(v, stale=True, stale_reason=f"QUOTE_STALE:{p.canonical_symbol}")
            vals.append(v)
        margin = Money.zero(self.cfg.account_currency)
        for p in self.engine.open_positions():
            if p.used_margin is not None and p.used_margin.currency == margin.currency:
                margin = margin + p.used_margin
        self.ledger.set_margin_used(margin)
        self.ledger.mark_to_market(vals, now, unresolved_order_outcomes=self.engine.unresolved_count(),
                                   extra_stale_reasons=tuple(extra))
        return self.ledger.snapshot(now)

    # ----------------------------------------------------------- protective
    async def _protective(self, now: datetime, snap) -> None:
        """Exits never consult the model or probability (T24)."""
        assert self.engine is not None
        if self.record.state not in (SessionState.RUNNING, SessionState.PAUSED_ENTRIES, SessionState.BLOCKED,
                                     SessionState.RECONCILING, SessionState.EXIT_PENDING, SessionState.STOPPING):
            return
        forced = self.timing.forced_exit_at(now) if self.timing else None
        recs = {r.position.position_id: r for r in self.stores.session_positions(self.sid)}
        for p in self.engine.open_positions():
            rec = recs.get(p.position_id)
            reason: ExitReason | None = None
            if rec is not None and now >= rec.exit_deadline:
                reason = ExitReason.MAX_HOLDING_TIME
            elif self.record.deadline is not None and now >= self.record.deadline:
                reason = ExitReason.SESSION_DEADLINE
            elif self.timing and self.timing.flatten_enforced and forced is not None and forced - now <= timedelta(seconds=60):
                reason = ExitReason.DAILY_FLATTEN
            if reason is None:
                reason = self._margin_protection_reason(p)
            if reason is not None:
                self.engine.close_position(p.position_id, reason, CommandPriority.PROTECTIVE, self.fence, now)  # type: ignore[arg-type]
        for pid, why in self.engine.server_closes:
            self._last_exit_at = now
            self.stores.notify(Notification(level=NotificationLevel.INFO, title=f"Position closed by broker: {why}",
                                            message=f"Position {pid} closed ({why}).", created_at=now,
                                            session_id=self.sid, code=str(why)))
        self.engine.server_closes.clear()

    def _margin_protection_reason(self, p) -> ExitReason | None:
        if self.cfg.market_type is not MarketType.FOREX or self.cfg.risk is None:
            return None
        s = self._account_snapshot
        if s is None or s.equity is None or s.free_margin is None:
            return ExitReason.MARGIN_PROTECTION  # unknown broker equity on a margined position
        if s.equity.amount > 0 and s.free_margin.amount < s.equity.amount * self.cfg.risk.margin_protection_free_margin_ratio:
            return ExitReason.MARGIN_PROTECTION
        return None

    # ------------------------------------------------------------- states
    async def _drive_states(self, now: datetime) -> None:
        assert self.engine is not None
        st = self.record.state
        open_n = len(self.engine.open_positions())
        if st is SessionState.STOPPING:
            if open_n == 0 and self.engine.unresolved_count() == 0 and self.engine.pending_entry_count() == 0:
                self._transition(SessionState.RECONCILING, now, "flat; verifying")
                await self._reconcile(ReconcileReason.PRE_COMPLETION, now)
            elif any(self.engine.exit_attempts(p.position_id) >= 2 for p in self.engine.open_positions()):
                self._transition(SessionState.EXIT_PENDING, now, "exit not completed; retrying")
        elif st is SessionState.EXIT_PENDING:
            if open_n == 0 and self.engine.unresolved_count() == 0:
                self._transition(SessionState.RECONCILING, now, "exits completed; verifying")
                await self._reconcile(ReconcileReason.PRE_COMPLETION if self.record.controls.stop_requested
                                      else ReconcileReason.PERIODIC, now)
        elif st is SessionState.RECONCILING:
            await self._reconcile(ReconcileReason.PERIODIC, now)
        elif st is SessionState.BLOCKED:
            if self._last_reconcile is None or now - self._last_reconcile > timedelta(seconds=30):
                self._transition(SessionState.RECONCILING, now, "retry reconciliation")
                await self._reconcile(ReconcileReason.PERIODIC, now)
        elif st in (SessionState.RUNNING, SessionState.PAUSED_ENTRIES):
            if self.engine.unresolved_count():
                self._transition(SessionState.RECONCILING, now, "unknown order outcome")
                await self._reconcile(ReconcileReason.UNKNOWN_OUTCOME, now)
            elif self.timing and self.timing.flatten_enforced and open_n and any(
                    self.engine.exit_attempts(p.position_id) >= 2 for p in self.engine.open_positions()):
                self._transition(SessionState.EXIT_PENDING, now, "daily flatten not completed")
            elif self._last_reconcile is None or now - self._last_reconcile >= timedelta(
                    seconds=self.cfg.execution.reconcile_interval_seconds if self.cfg.execution else 60):
                await self._periodic_reconcile(now)

    async def _periodic_reconcile(self, now: datetime) -> None:
        assert self.engine is not None and self.fence is not None
        result = await self.engine.reconcile(ReconcileReason.PERIODIC, self.fence, now, self.record.started_at)
        self._last_reconcile = now
        self._save(now, observed=result.observed, last_reconciled_at=now)
        if result.observed.unknown_ownership_records:
            self._transition(SessionState.BLOCKED, now, "unknown ownership on the account")

    # ----------------------------------------------------------- decisions
    def _pre_dispatch_guard(self, intent, now: datetime) -> GateDecision:
        if not entries_permitted(self.record.state, controls=self.record.controls):
            return GateDecision.block("pre_dispatch", "ENTRIES_NOT_PERMITTED", "entries are not permitted now")
        max_age = timedelta(seconds=self.cfg.execution.max_entry_queue_age_seconds if self.cfg.execution else 10)
        if now - intent.created_at > max_age:
            return GateDecision.block("pre_dispatch", "QUEUE_AGE", "entry waited too long in the queue")
        return GateDecision.allow("pre_dispatch")

    def _log(self, rec: DecisionRecord) -> None:
        self.stores.append_decision(rec)

    def _no_trade(self, now: datetime, sym: str, gates: list[GateDecision], *, direction: Direction | None = None,
                  extra: str = "", force: bool = False, cost=None, prob=None) -> None:
        codes = tuple(dict.fromkeys(g.code for g in gates))
        key = ",".join(codes)
        last = self._last_logged_codes.get(sym)
        if not force and last is not None and last[0] == key and now - last[1] < timedelta(minutes=15):
            return  # same reason as last time: avoid flooding the log
        self._last_logged_codes[sym] = (key, now)
        reasons = tuple(dict.fromkeys(gate_code_to_reason(c) for c in codes)) or (NoTradeReason.NO_SIGNAL,)
        explanation = "; ".join(g.reason for g in gates if g.reason and g.reason != "ok") or extra or "no signal"
        self._log(DecisionRecord(
            decision_id=f"dec-{uuid.uuid4().hex[:20]}", session_id=self.sid, mode=self.cfg.mode, decided_at=now,
            canonical_symbol=sym, direction=direction, strategy_version=self.cfg.strategy_version,
            model_version=self.cfg.model_version, research_spec_id=getattr(self.research_spec, "spec_id", None),
            calibrated_probability=prob, expected_net_outcome=None, cost_estimate=cost, risk_reservation=None,
            outcome=DecisionOutcome.NO_TRADE, reasons=reasons, gate_codes=codes, explanation=explanation[:500],
            research_unvalidated=self.cfg.mode is Mode.RESEARCH_SIMULATION))

    async def _decide(self, now: datetime, snap) -> None:  # noqa: C901 - one gate list
        assert self.engine is not None and self.ledger is not None and self.strategy is not None
        cfg = self.cfg
        spec_r = self.research_spec
        freq = spec_r.decision_frequency if spec_r else timedelta(minutes=1)
        policy = self._freshness()
        for sym in cfg.allowed_instruments:
            last = self._last_decision_at.get(sym)
            if last is not None and now - last < freq:
                continue
            self._last_decision_at[sym] = now
            mspec = self.specs.get(sym)
            espec = self.exec_specs.get(sym)
            if mspec is None or espec is None:
                self._no_trade(now, sym, [GateDecision.block("instrument", "INSTRUMENT_UNRESOLVED", "instrument unresolved")])
                continue
            q = self._quotes.get(mspec.broker_instrument_id)
            gates: list[GateDecision] = []
            if q is None:
                self._no_trade(now, sym, [GateDecision.block("quote_freshness", "STALE_QUOTE", "no quote yet")])
                continue
            gates.append(quote_freshness_gate(event_time=q.time, received_at=q.received_at, now=now, policy=policy))
            gates.append(GateDecision.allow("clock_health") if self._clock_health and
                         self._clock_health.status is ClockHealthStatus.OK else
                         GateDecision.block("clock_health", "CLOCK_UNHEALTHY", "clock health not established"))
            gates.append(self.quality.gate(sym, now))
            hold = timedelta(minutes=cfg.execution.max_holding_minutes if cfg.execution else 15)
            if self.timing:
                gates.append(self.timing.entry_gate(now, hold))
            gates.append(spread_gate(q, mspec, cfg.filters))
            view = self.history.view(now)
            mids = [x.mid for x in view.quotes(sym, now - timedelta(minutes=60))]
            gates.append(volatility_gate(mids[-60:], mids, cfg.filters))
            if self._last_exit_at and cfg.execution and now - self._last_exit_at < timedelta(
                    seconds=cfg.execution.cooldown_seconds_after_exit):
                gates.append(GateDecision.block("cooldown", "COOLDOWN", "cooling down after an exit"))
            self._entries_this_hour = [t for t in self._entries_this_hour if now - t < timedelta(hours=1)]
            if cfg.execution and len(self._entries_this_hour) >= cfg.execution.max_entries_per_hour:
                gates.append(GateDecision.block("frequency", "ENTRY_FREQUENCY", "hourly entry limit reached"))
            if len(self.engine.open_positions()) + self.engine.pending_entry_count() >= cfg.max_concurrent_positions:
                gates.append(GateDecision.block("concurrency", "CONCURRENCY_LIMIT", "maximum concurrent positions reached"))
            if snap.stale:
                gates.append(GateDecision.block("valuation", "VALUATION_STALE", "; ".join(snap.stale_reasons)[:200]))
            ok, blocking = combine_gates(gates)
            if not ok:
                self._no_trade(now, sym, blocking)
                continue
            signal = self.strategy.evaluate(mspec, q, view, now)
            if signal is None:
                self._no_trade(now, sym, [GateDecision.block("signal", "NO_SIGNAL", "the hypothesis produced no signal")])
                continue
            if signal.direction not in cfg.allowed_directions:
                self._no_trade(now, sym, [GateDecision.block("direction", "DIRECTION_NOT_ALLOWED",
                                                             "direction not allowed")], direction=signal.direction)
                continue
            caps = await self.execution.capabilities()
            positions = await self.execution.open_positions()
            attributed = [self.engine._attribute(p) for p in positions]  # noqa: SLF001
            net = netting_entry_permitted(caps.position_mode, espec.broker_instrument_id, signal.direction, attributed)
            if not net.allowed:
                self._no_trade(now, sym, [net], direction=signal.direction, force=True)
                continue
            eq = self._execution_quote(espec)
            if eq is None:
                self._no_trade(now, sym, [GateDecision.block("quote_freshness", "STALE_QUOTE", "no execution quote")])
                continue
            ccy = cfg.account_currency
            held = self.engine.held_risk()
            allowance = self.ledger.remaining_loss_allowance(now, pending_reservations=held)
            acct = self._account_snapshot
            req = SizingRequest(
                instrument=espec, direction=signal.direction, quote=eq, stop_loss_price=signal.stop_loss,
                take_profit_price=signal.take_profit, account_currency=ccy,
                session_allocation=Money(cfg.initial_budget, ccy),
                per_trade_risk_limit=Money(cfg.risk.max_risk_per_trade, ccy),  # type: ignore[union-attr]
                remaining_session_loss_allowance=allowance, effective_leverage_cap=cfg.effective_leverage_cap(),
                current_notional_exposure=snap.notional_exposure,
                free_margin=acct.free_margin if acct and acct.free_margin and acct.currency == ccy else None,
                margin_buffer_ratio=cfg.risk.margin_buffer_ratio,  # type: ignore[union-attr]
                slippage_allowance_bps=cfg.risk.slippage_allowance_bps,  # type: ignore[union-attr]
                max_notional_exposure=Money(cfg.risk.max_notional_exposure, ccy) if cfg.risk and cfg.risk.max_notional_exposure else None,
                broker_equity=acct.equity if acct and acct.equity and acct.currency == ccy else None,
                min_free_margin_ratio_after_entry=cfg.risk.min_free_margin_ratio_after_entry,  # type: ignore[union-attr]
                valuation_stale=snap.stale)
            sizing = DefaultPositionSizer().size(req, self.converter, RuleMarginCalculator())
            if not sizing.ok:
                self._no_trade(now, sym, [GateDecision.block("sizing", str(b.code), b.message) for b in sizing.blockers],
                               direction=signal.direction, cost=sizing.estimated_round_trip_commission)
                continue
            ev_gate = evidence_gate(signal, mode=cfg.mode, record=None, session_key=session_strategy_key(cfg),
                                    session_threshold=cfg.minimum_validated_probability, expected_value=None,
                                    broker_name=self.broker_name, spec=spec_r, now=now)
            if not ev_gate.allowed:
                self._no_trade(now, sym, [ev_gate], direction=signal.direction,
                               cost=sizing.estimated_round_trip_commission)
                continue
            tp_dist = abs(signal.take_profit - eq.entry_price(signal.direction)) if signal.take_profit else None
            template = OrderRequest(
                client_order_id="PENDING", session_id=self.sid, account_id=self.execution.account.account_id,
                instrument_id=espec.broker_instrument_id, canonical_symbol=sym, intent=OrderIntent.OPEN,
                direction=signal.direction, order_type=OrderType.MARKET, quantity=sizing.quantity, created_at=now,  # type: ignore[arg-type]
                protection=ProtectionSpec(stop_loss_distance=sizing.stop_loss_distance,
                                          take_profit_distance=tp_dist if tp_dist and tp_dist > 0 else None))
            decision_id = f"dec-{uuid.uuid4().hex[:20]}"
            loss_capacity = snap.equity - self.record.target.loss_floor_equity  # type: ignore[union-attr]
            loss_capacity = loss_capacity - snap.planned_stop_risk
            res = self.engine.submit_entry(
                request_template=template, canonical_symbol=sym, planned_loss=sizing.planned_loss_at_stop,  # type: ignore[arg-type]
                margin=sizing.margin_required, notional=sizing.notional_exposure or Money.zero(ccy),
                loss_capacity=loss_capacity, max_open_reservations=cfg.max_concurrent_positions,
                max_notional=Money(cfg.risk.max_notional_exposure, ccy) if cfg.risk and cfg.risk.max_notional_exposure else None,
                decision_id=decision_id, decision_reference_price=eq.entry_price(signal.direction),
                fence=self.fence, now=now)  # type: ignore[arg-type]
            if isinstance(res, ReservationRefusal):
                self._no_trade(now, sym, [GateDecision.block("reservation", res.code, res.message)],
                               direction=signal.direction, force=True)
                continue
            self._entries_this_hour.append(now)
            self._log(DecisionRecord(
                decision_id=decision_id, session_id=self.sid, mode=cfg.mode, decided_at=now, canonical_symbol=sym,
                direction=signal.direction, strategy_version=cfg.strategy_version, model_version=cfg.model_version,
                research_spec_id=signal.research_spec_id, calibrated_probability=signal.calibrated_probability,
                expected_net_outcome=None, cost_estimate=sizing.estimated_round_trip_commission,
                risk_reservation=res.reservation.planned_loss, reservation_id=res.reservation.reservation_id,
                outcome=DecisionOutcome.ENTRY_APPROVED, reasons=(), gate_codes=(ev_gate.code,),
                explanation=(f"{ev_gate.reason}. Size {sizing.quantity} {espec.base_currency}, planned loss at stop "
                             f"{sizing.planned_loss_at_stop}."), research_unvalidated=cfg.mode is Mode.RESEARCH_SIMULATION,
                intent_id=res.intent.intent_id))

    def _execution_quote(self, espec: InstrumentSpec) -> Quote | None:
        return self.execution.last_quote(espec.broker_instrument_id)

    # ============================================================ read model
    def publish(self, now: datetime) -> None:
        try:
            state = self.dashboard(now)
        except Exception as exc:  # noqa: BLE001 - never let display break supervision
            self.stores.notify(Notification(level=NotificationLevel.WARNING, title="Dashboard build failed",
                                            message=str(exc)[:300], created_at=now, session_id=self.sid,
                                            code="READ_MODEL_ERROR"))
            return
        self.stores.publish(self.sid, state.model_dump_json(), self.fence, now, timedelta(seconds=15),
                            worker_id=self.worker_id)

    def dashboard(self, now: datetime) -> dto.DashboardState:
        from backend.sessions.read_model import build_dashboard
        return build_dashboard(self, now)


def _exit_reason(reason: SessionEndReason) -> ExitReason:
    return {
        SessionEndReason.TARGET_TRIGGERED: ExitReason.TARGET_REACHED,
        SessionEndReason.MAX_LOSS_REACHED: ExitReason.MAX_SESSION_LOSS,
        SessionEndReason.DEADLINE_REACHED: ExitReason.SESSION_DEADLINE,
        SessionEndReason.USER_STOPPED: ExitReason.USER_REQUEST,
        SessionEndReason.EMERGENCY_STOP: ExitReason.EMERGENCY,
        SessionEndReason.PROTECTION_FAILURE: ExitReason.PROTECTION_FAILURE,
        SessionEndReason.FATAL_ERROR: ExitReason.EMERGENCY,
    }.get(reason, ExitReason.USER_REQUEST)


_ = (BrokerEnvironment, FigureSource, MarketStatus, Ownership, PositionStatus, SessionOutcome, ReadinessFlags,
     READINESS_CATEGORIES, ReadinessCategory, ReadinessItem, ReadinessPanel, ReadinessStatus, NoValidatedModels,
     spread_in_pips, lot_equivalent, compute_performance, Decimal)
