"""The supervised trading worker (v1.3 sections 1, 5; S14).

Owns every broker socket and every lease-guarded write. The API process only
appends commands and reads the published read model, so closing or reloading
the browser - or restarting the API - never interrupts supervision.

Responsibilities per tick:

* heartbeat;
* pre-start commands (PREFLIGHT, START, CANCEL_DRAFT, DISCOVER_ACCOUNTS);
* one :class:`SessionRuntime` per started session (exactly one per session id:
  connection events and token refreshes never create a second one - T21);
* crash recovery on startup: every unfinished session is resumed through
  RECONCILING before any entry (S3).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from backend.app.registry import AdapterRegistry
from backend.brokers.base import ConnectionEvent, ExecutionEvent, QuoteEvent
from backend.config.schema import PreflightResult
from backend.core.enums import BrokerEnvironment, Mode, SessionEndReason, SessionOutcome, SessionState
from backend.core.errors import LeaseLostError
from backend.core.ports import Notification, NotificationLevel
from backend.core.state import transition_refusal
from backend.persistence.ports import CommandState, ControlCommandRecord, SessionRecord, WorkerCommandKind
from backend.persistence.sqlite_store import SqliteStores
from backend.security.redaction import redact_text
from backend.services.dto import AccountView, StartResult
from backend.sessions.preflight import PreflightInputs, run_preflight
from backend.sessions.runtime import SessionRuntime
from backend.strategies.baselines import spec_for_version

__all__ = ["Worker"]

log = logging.getLogger("ultronv2.worker")

_PRESTART = {WorkerCommandKind.PREFLIGHT, WorkerCommandKind.START, WorkerCommandKind.CANCEL_DRAFT,
             WorkerCommandKind.DISCOVER_ACCOUNTS, WorkerCommandKind.SELECT_ACCOUNT}


class Worker:
    def __init__(self, *, stores: SqliteStores, registry: AdapterRegistry, clock: Callable[[], datetime],
                 worker_id: str | None = None) -> None:
        self.stores = stores
        self.registry = registry
        self.clock = clock
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:10]}"
        self.runtimes: dict[str, SessionRuntime] = {}
        self._stopping = False
        registry.set_event_handler(self._route_event)

    # ------------------------------------------------------------- routing
    async def _route_event(self, ev) -> None:
        """Single handler per adapter: execution events go to the owning
        runtime (store-before-apply happens inside its engine); connection
        events never create a runtime."""
        if isinstance(ev, QuoteEvent):
            return
        account_id = getattr(ev, "account_id", None)
        for rt in list(self.runtimes.values()):
            if rt.execution.account.account_id == account_id or account_id is None:
                if isinstance(ev, ExecutionEvent):
                    await rt.on_broker_event(ev)
                elif isinstance(ev, ConnectionEvent):
                    rt._needs_reconcile = True  # noqa: SLF001 - reconnect -> reconcile before entries

    # ------------------------------------------------------------- lifecycle
    async def recover(self) -> None:
        for rec in self.stores.list_unfinished():
            if rec.session_id in self.runtimes:
                continue
            try:
                rt = await self._build_runtime(rec)
                await rt.resume(self.clock())
                self.runtimes[rec.session_id] = rt
            except Exception as exc:  # noqa: BLE001
                self._notify(rec.session_id, NotificationLevel.CRITICAL, "Session could not be resumed",
                             f"{type(exc).__name__}: {redact_text(str(exc))}", "RESUME_FAILED")

    async def run_forever(self, interval: float = 1.0) -> None:
        await self.recover()
        while not self._stopping:
            await self.tick(self.clock())
            await asyncio.sleep(interval)

    def stop(self) -> None:
        self._stopping = True

    async def tick(self, now: datetime) -> None:
        self.stores.heartbeat(self.worker_id, now)
        for cmd in self.stores.pending_commands(None):
            if cmd.session_id in self.runtimes and cmd.kind not in _PRESTART:
                continue  # the runtime applies its own controls under its fence
            await self._handle(cmd, now)
        for sid, rt in list(self.runtimes.items()):
            try:
                await rt.cycle(now)
            except LeaseLostError as exc:
                self._notify(sid, NotificationLevel.CRITICAL, "Worker lost the execution lease",
                             f"This worker stopped dispatching for the session: {exc}", "LEASE_LOST")
                self.runtimes.pop(sid, None)
                continue
            except Exception as exc:  # noqa: BLE001 - supervision must continue
                log.exception("cycle failed for %s", sid)
                self._notify(sid, NotificationLevel.WARNING, "Cycle error (supervision continues)",
                             f"{type(exc).__name__}: {redact_text(str(exc))}"[:400], "CYCLE_ERROR")
            if rt.record.state is SessionState.COMPLETED:
                self.runtimes.pop(sid, None)

    # -------------------------------------------------------------- commands
    def _notify(self, sid: str | None, level: NotificationLevel, title: str, msg: str, code: str) -> None:
        self.stores.notify(Notification(level=level, title=title, message=msg, created_at=self.clock(),
                                        session_id=sid, code=code))

    async def _handle(self, cmd: ControlCommandRecord, now: datetime) -> None:
        try:
            if cmd.kind is WorkerCommandKind.DISCOVER_ACCOUNTS:
                payload = json.loads(cmd.payload_json or "{}")
                cid = payload["connection_id"]
                accounts = await self.registry.list_accounts(cid)
                p, e = self.registry._parse(cid)  # noqa: SLF001
                views = [AccountView(connection_id=cid, provider=a.provider, environment=a.environment,
                                     account_id=a.account_id, display_name=a.display_name, broker_name=a.broker_name,
                                     currency=a.currency, supported_markets=tuple(sorted(a.supported_markets)),
                                     can_trade=a.can_trade, selectable=a.selectable, refusal_reason=a.refusal_reason)
                         for a in accounts]
                self.stores.mark_command(cmd.command_id, CommandState.APPLIED,
                                         json.dumps([v.model_dump(mode="json") for v in views]), None, now)
            elif cmd.kind is WorkerCommandKind.PREFLIGHT:
                res = await self._preflight(cmd.session_id or "", now)
                self.stores.mark_command(cmd.command_id, CommandState.APPLIED, res.model_dump_json(), None, now)
            elif cmd.kind is WorkerCommandKind.START:
                res = await self._start(cmd.session_id or "", now)
                self.stores.mark_command(cmd.command_id, CommandState.APPLIED if res.started else CommandState.REFUSED,
                                         res.model_dump_json(), None if res.started else "PREFLIGHT_BLOCKED", now)
            elif cmd.kind is WorkerCommandKind.CANCEL_DRAFT:
                self._cancel_draft(cmd.session_id or "", now)
                self.stores.mark_command(cmd.command_id, CommandState.APPLIED, None, None, now)
            else:
                self.stores.mark_command(cmd.command_id, CommandState.REFUSED, None, "SESSION_NOT_RUNNING", now)
        except Exception as exc:  # noqa: BLE001
            self.stores.mark_command(cmd.command_id, CommandState.FAILED, None,
                                     f"{type(exc).__name__}: {redact_text(str(exc))}"[:300], now)

    async def _preflight_inputs(self, rec: SessionRecord, now: datetime) -> PreflightInputs:
        cfg = rec.config
        account = caps = snap = None
        specs: dict = {}
        quotes: dict = {}
        available, reason = True, ""
        try:
            market = await self.registry.market_session(cfg)
            account = market.account
            caps = await market.capabilities()
            wanted = list(dict.fromkeys(list(cfg.allowed_instruments) + ["EURUSD", "USDZAR", "USDJPY", "GBPUSD"]))
            specs = await market.resolve_instruments(wanted)
            await market.subscribe_quotes([s.broker_instrument_id for s in specs.values()])
            tick = getattr(market, "tick", None)
            for _ in range(30):
                if callable(tick):
                    await tick(now)
                quotes = {s.broker_instrument_id: q for s in specs.values()
                          if (q := market.last_quote(s.broker_instrument_id)) is not None}
                if all(s.broker_instrument_id in quotes for s in specs.values() if s.canonical_symbol in cfg.allowed_instruments):
                    break
                await asyncio.sleep(0.1)
            snap = await market.account_snapshot()
        except Exception as exc:  # noqa: BLE001
            available, reason = False, redact_text(str(exc))[:200]
        in_use = None
        if cfg.mode is Mode.BROKER_DEMO:
            for other in self.stores.list_unfinished():
                if other.session_id != rec.session_id and other.config.account_id == cfg.account_id and \
                        other.config.mode is Mode.BROKER_DEMO:
                    in_use = other.session_id
        return PreflightInputs(config=cfg, now=now, account=account, capabilities=caps, specs=specs, quotes=quotes,
                               account_snapshot=snap,
                               research_spec=spec_for_version(cfg.strategy_version or "", cfg.trading_style),
                               model_record_available=False, account_in_use_by=in_use, adapter_available=available,
                               adapter_reason=reason)

    def _draft_state(self, rec: SessionRecord, new: SessionState, now: datetime, **changes) -> SessionRecord:
        if rec.state is new and not changes:
            return rec
        if rec.state is not new:
            if transition_refusal(rec.state, SessionState.PREFLIGHT, controls=rec.controls) is None and new is not SessionState.PREFLIGHT:
                rec = self.stores.save_draft(dataclasses.replace(rec, state=SessionState.PREFLIGHT), rec.version, now)
            if transition_refusal(rec.state, new, controls=rec.controls) is not None and rec.state is not new:
                return rec
        return self.stores.save_draft(dataclasses.replace(rec, state=new, **changes), rec.version, now)

    async def _preflight(self, sid: str, now: datetime) -> PreflightResult:
        rec = self.stores.get(sid)
        if rec is None or rec.controls.started:
            raise ValueError("preflight runs only before Start")
        res = run_preflight(await self._preflight_inputs(rec, now))
        self._draft_state(rec, SessionState.READY if res.passed else SessionState.BLOCKED, now,
                          blockers=tuple(str(i.code) for i in res.blockers))
        return res

    async def _start(self, sid: str, now: datetime) -> StartResult:
        rec = self.stores.get(sid)
        if rec is None:
            raise KeyError(sid)
        if rec.controls.started:
            return StartResult(session_id=sid, started=sid in self.runtimes, state=rec.state,
                               preflight=PreflightResult(evaluated_at=now, issues=(), review=None))
        res = run_preflight(await self._preflight_inputs(rec, now))  # atomic re-run at Start
        rec = self._draft_state(rec, SessionState.READY if res.passed else SessionState.BLOCKED, now,
                                blockers=tuple(str(i.code) for i in res.blockers))
        if not res.passed:
            return StartResult(session_id=sid, started=False, state=rec.state, preflight=res)
        rt = await self._build_runtime(rec)
        await rt.start(now)
        self.runtimes[sid] = rt
        return StartResult(session_id=sid, started=True, state=rt.record.state, preflight=res)

    def _cancel_draft(self, sid: str, now: datetime) -> None:
        rec = self.stores.get(sid)
        if rec is None or rec.controls.started:
            raise ValueError("only never-started sessions can be cancelled")
        controls = dataclasses.replace(rec.controls, stop_requested=SessionEndReason.CANCELLED_BEFORE_START,
                                       stop_requested_at=now)
        self.stores.save_draft(dataclasses.replace(rec, state=SessionState.COMPLETED, controls=controls,
                                                   outcome=SessionOutcome.CANCELLED_BEFORE_START, ended_at=now),
                               rec.version, now)

    async def _build_runtime(self, rec: SessionRecord) -> SessionRuntime:
        market = await self.registry.market_session(rec.config)
        seed = int(rec.session_id[:8], 16)
        execution = await self.registry.execution_session(rec.session_id, rec.config, market=market, seed=seed)
        label = getattr(market, "data_source", None) or f"{market.account.provider} {market.account.environment} quotes"
        return SessionRuntime(record=rec, stores=self.stores, market=market, execution=execution, clock=self.clock,
                              worker_id=self.worker_id, broker_name=market.account.broker_name,
                              data_source_label=label)


_ = (BrokerEnvironment, timedelta, timezone)
