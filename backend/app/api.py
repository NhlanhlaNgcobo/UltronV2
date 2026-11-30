"""FastAPI application (WP-F). Binds to 127.0.0.1; every non-health route
needs the local bearer token. The API never holds a lease or a broker socket:
pre-start commands and controls are appended to the command store and the
worker applies them; dashboards are read from the worker-published model.

Secrets: the Settings routes accept credential values (write-only) and never
return them - responses carry only masked hints.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from backend.app.registry import AdapterRegistry
from backend.config.schema import SessionConfig, config_diff
from backend.core.enums import (
    BrokerEnvironment,
    Direction,
    MarketType,
    Mode,
    Provider,
    SessionState,
    TradingStyle,
)
from backend.core.ids import new_session_id
from backend.core.money import Money
from backend.core.ports import AuditCategory, AuditEvent
from backend.core.state import SessionControls
from backend.persistence.ports import CommandState, ControlCommandRecord, SessionRecord, WorkerCommandKind
from backend.persistence.sqlite_store import SqliteStores
from backend.security.credentials import CREDENTIAL_FIELDS, CredentialVault
from backend.services.dto import HistoryQuery, HistoryRow, HistoryTotals
from backend.strategies.baselines import registered_specs

__all__ = ["create_app"]

_PRESTART_STATES = {SessionState.DRAFT, SessionState.PREFLIGHT, SessionState.READY, SessionState.BLOCKED}


class CredentialIn(BaseModel):
    provider: Provider
    environment: BrokerEnvironment
    name: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4096)


class DraftEditIn(BaseModel):
    changes: dict[str, Any]
    expected_version: int


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(*, stores: SqliteStores, vault: CredentialVault, registry: AdapterRegistry, api_token: str,
               cors_origins: tuple[str, ...] = ("http://127.0.0.1:5173", "http://localhost:5173"),
               command_timeout: float = 20.0, oauth=None) -> FastAPI:
    app = FastAPI(title="UltronV2", version="0.1.0", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.add_middleware(CORSMiddleware, allow_origins=list(cors_origins), allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"])

    def auth(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        if not secrets.compare_digest(authorization[7:], api_token):
            raise HTTPException(401, "invalid token")
        return "local-user"

    def audit(action: str, actor: str, session_id: str | None = None, **details: object) -> None:
        stores.record_audit(AuditEvent(category=AuditCategory.AUTH if action.startswith("credential") else AuditCategory.CONFIG,
                                       action=action, occurred_at=_now(), session_id=session_id, actor=actor,
                                       details={k: str(v) for k, v in details.items()}))

    async def submit(kind: WorkerCommandKind, actor: str, session_id: str | None = None, payload: dict | None = None,
                     wait: bool = True) -> ControlCommandRecord:
        cmd = ControlCommandRecord(command_id=f"cmd-{uuid.uuid4().hex}", kind=kind, session_id=session_id, actor=actor,
                                   payload_json=json.dumps(payload or {}), created_at=_now(),
                                   state=CommandState.PENDING, result_json=None, applied_at=None, error_code=None)
        stores.append_command(cmd)
        if not wait:
            return cmd
        deadline = _now() + timedelta(seconds=command_timeout)
        while _now() < deadline:
            cur = stores.get_command(cmd.command_id)
            if cur is not None and cur.state is not CommandState.PENDING:
                return cur
            await asyncio.sleep(0.2)
        hb = stores.last_heartbeat()
        detail = "the trading worker is not running" if hb is None or _now() - hb > timedelta(seconds=10) else \
            "the worker is busy; the command stays queued and will be applied"
        raise HTTPException(504, detail)

    def get_record(session_id: str) -> SessionRecord:
        rec = stores.get(session_id)
        if rec is None:
            raise HTTPException(404, "session not found")
        return rec

    # ------------------------------------------------------------------ health
    @app.get("/api/health")
    def health() -> dict:
        hb = stores.last_heartbeat()
        return {"ok": True, "worker_heartbeat": hb.isoformat() if hb else None,
                "worker_alive": hb is not None and _now() - hb < timedelta(seconds=10), "live_trading_enabled": False}

    # ----------------------------------------------------------- catalogue
    @app.get("/api/catalogue")
    def catalogue(actor: str = Depends(auth)) -> dict:
        providers = [dataclasses.asdict(p) for p in registry.providers()]
        conns = [dataclasses.asdict(c) for c in registry.connections()]
        strategies = [{
            "strategy_version": f"{s.spec_id}@{s.version}", "spec_id": s.spec_id, "title": s.title,
            "market_type": s.market_type, "trading_style": s.trading_style, "instruments": list(s.instruments),
            "directions": list(s.directions), "max_hold_minutes": int(s.max_hold.total_seconds() // 60),
            "research_hypothesis": s.research_hypothesis, "no_trade_reference": s.is_no_trade_reference,
            "entry_predicate": s.entry_predicate, "validated": False} for s in registered_specs()]
        modes = [{"mode": "PAPER", "enabled": True}, {"mode": "RESEARCH_SIMULATION", "enabled": True},
                 {"mode": "BROKER_DEMO", "enabled": True},
                 {"mode": "LIVE", "enabled": False, "reason": "disabled in this build"}]
        return {"providers": providers, "connections": conns, "strategies": strategies, "modes": modes}

    @app.post("/api/connections/{connection_id}/accounts")
    async def discover(connection_id: str, actor: str = Depends(auth)) -> list:
        cmd = await submit(WorkerCommandKind.DISCOVER_ACCOUNTS, actor, payload={"connection_id": connection_id})
        if cmd.state is not CommandState.APPLIED:
            raise HTTPException(400, cmd.error_code or "account discovery failed")
        return json.loads(cmd.result_json or "[]")

    # ------------------------------------------------------------ settings
    @app.get("/api/settings/fields")
    def credential_fields(actor: str = Depends(auth)) -> dict:
        return {p.value: [dataclasses.asdict(f) for f in fs] for p, fs in CREDENTIAL_FIELDS.items()}

    @app.get("/api/settings/credentials")
    def list_credentials(actor: str = Depends(auth)) -> list:
        return [{"provider": m.provider, "environment": m.environment, "name": m.name, "hint": m.hint,
                 "updated_at": m.updated_at.isoformat()} for m in vault.list()]

    @app.put("/api/settings/credentials")
    def put_credential(body: CredentialIn, actor: str = Depends(auth)) -> dict:
        try:
            meta = vault.put(body.provider, body.environment, body.name, body.value, _now())
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        audit("credential.stored", actor, provider=body.provider, environment=body.environment, name=body.name)
        return {"provider": meta.provider, "environment": meta.environment, "name": meta.name, "hint": meta.hint,
                "updated_at": meta.updated_at.isoformat()}

    @app.delete("/api/settings/credentials/{provider}/{environment}")
    def delete_credentials(provider: Provider, environment: BrokerEnvironment, name: str | None = None,
                           actor: str = Depends(auth)) -> dict:
        n = vault.delete(provider, environment, name)
        audit("credential.deleted", actor, provider=provider, environment=environment, name=name or "*")
        return {"deleted": n}

    # --------------------------------------------------------------- oauth
    @app.post("/api/oauth/ctrader/start")
    async def oauth_start(actor: str = Depends(auth)) -> dict:
        if oauth is None:
            raise HTTPException(503, "cTrader OAuth is not available")
        try:
            return await oauth.start(BrokerEnvironment.DEMO)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/oauth/ctrader/callback", response_class=HTMLResponse)
    async def oauth_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> str:
        # No bearer token here: the broker redirects the browser. The server-side
        # state nonce authenticates the flow; the code is exchanged immediately.
        if oauth is None or error or not code:
            return "<h3>Authorisation was not completed.</h3><p>You can close this tab and try again from Settings.</p>"
        try:
            await oauth.complete(code, state or "")
        except Exception as exc:  # noqa: BLE001
            return f"<h3>Authorisation failed</h3><p>{type(exc).__name__}. Return to Settings and try again.</p>"
        return "<h3>cTrader demo connected.</h3><p>You can close this tab and return to UltronV2.</p>"

    # ------------------------------------------------------------ sessions
    @app.post("/api/sessions")
    def create_session(config: dict, actor: str = Depends(auth)) -> dict:
        try:
            cfg = SessionConfig.model_validate(config)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, str(exc)) from None
        if cfg.mode is Mode.LIVE:
            raise HTTPException(400, "Live trading is disabled in this build")
        sid = new_session_id()
        rec = SessionRecord(session_id=sid, config=cfg, state=SessionState.DRAFT, version=1, created_at=_now(),
                            controls=SessionControls(started=False, entries_paused=False, stop_requested=None,
                                                     stop_requested_at=None, emergency=False))
        stores.create(rec)
        audit("session.draft_created", actor, sid, mode=cfg.mode, market=cfg.market_type)
        return _draft_view(rec)

    @app.get("/api/sessions")
    def list_sessions(mode: Mode | None = None, actor: str = Depends(auth)) -> list:
        out = []
        for r in stores.list_sessions():
            if mode is not None and r.config.mode is not mode:
                continue
            out.append({"session_id": r.session_id, "mode": r.config.mode, "market_type": r.config.market_type,
                        "trading_style": r.config.trading_style, "provider": r.config.provider,
                        "account_id": r.config.account_id, "state": r.state, "created_at": r.created_at.isoformat(),
                        "started_at": r.started_at.isoformat() if r.started_at else None,
                        "ended_at": r.ended_at.isoformat() if r.ended_at else None,
                        "stop_reason": r.controls.stop_requested, "outcome": r.outcome,
                        "instruments": list(r.config.allowed_instruments), "currency": r.config.account_currency})
        return out

    @app.get("/api/sessions/{session_id}/draft")
    def get_draft(session_id: str, actor: str = Depends(auth)) -> dict:
        return _draft_view(get_record(session_id))

    @app.patch("/api/sessions/{session_id}/draft")
    def edit_draft(session_id: str, body: DraftEditIn, actor: str = Depends(auth)) -> dict:
        rec = get_record(session_id)
        if rec.controls.started or rec.state not in _PRESTART_STATES:
            raise HTTPException(409, "only drafts can be edited; running sessions accept tightening only")
        if rec.version != body.expected_version:
            raise HTTPException(409, "the draft changed; reload it")
        try:
            new_cfg, diff = rec.config.with_changes(**body.changes)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, str(exc)) from None
        new = stores.save_draft(dataclasses.replace(rec, config=new_cfg, state=SessionState.DRAFT), rec.version, _now(),
                                (AuditEvent(category=AuditCategory.CONFIG, action="session.draft_edited",
                                            occurred_at=_now(), session_id=session_id, actor=actor,
                                            details={"changes": json.dumps(list(body.changes), default=str)}),))
        return {"draft": _draft_view(new), "diff": [d.model_dump(mode="json") for d in diff],
                "risk_changes": [d.path for d in diff if d.risk_related]}

    @app.post("/api/sessions/{session_id}/preflight")
    async def preflight(session_id: str, actor: str = Depends(auth)) -> dict:
        get_record(session_id)
        cmd = await submit(WorkerCommandKind.PREFLIGHT, actor, session_id)
        if cmd.state is not CommandState.APPLIED:
            raise HTTPException(400, cmd.error_code or "preflight failed")
        return json.loads(cmd.result_json or "{}")

    @app.post("/api/sessions/{session_id}/start")
    async def start(session_id: str, actor: str = Depends(auth)) -> dict:
        rec = get_record(session_id)
        if rec.config.mode is Mode.LIVE:
            raise HTTPException(400, "Live trading is disabled in this build")
        cmd = await submit(WorkerCommandKind.START, actor, session_id)
        if cmd.result_json is None:
            raise HTTPException(400, cmd.error_code or "start failed")
        return json.loads(cmd.result_json)

    @app.post("/api/sessions/{session_id}/cancel")
    async def cancel(session_id: str, actor: str = Depends(auth)) -> dict:
        cmd = await submit(WorkerCommandKind.CANCEL_DRAFT, actor, session_id)
        if cmd.state is not CommandState.APPLIED:
            raise HTTPException(409, cmd.error_code or "cannot cancel")
        return _draft_view(get_record(session_id))

    def _control(kind: WorkerCommandKind):
        async def handler(session_id: str, actor: str = Depends(auth)) -> dict:
            rec = get_record(session_id)
            if not rec.controls.started:
                raise HTTPException(409, "session has not started")
            cmd = await submit(kind, actor, session_id, wait=False)
            for _ in range(int(command_timeout / 0.2)):
                cur = stores.get_command(cmd.command_id)
                if cur and cur.state is not CommandState.PENDING:
                    return {"command": cur.state, "error": cur.error_code}
                await asyncio.sleep(0.2)
            return {"command": "PENDING", "error": None}
        return handler

    # Stop always means USER_STOPPED; emergency always EMERGENCY_STOP (no reason parameter).
    app.post("/api/sessions/{session_id}/pause")(_control(WorkerCommandKind.PAUSE_ENTRIES))
    app.post("/api/sessions/{session_id}/resume")(_control(WorkerCommandKind.RESUME_ENTRIES))
    app.post("/api/sessions/{session_id}/stop")(_control(WorkerCommandKind.STOP_AND_FLATTEN))
    app.post("/api/sessions/{session_id}/emergency-stop")(_control(WorkerCommandKind.EMERGENCY_STOP))

    @app.get("/api/sessions/{session_id}/dashboard")
    def dashboard(session_id: str, actor: str = Depends(auth)) -> JSONResponse:
        rec = get_record(session_id)
        pub = stores.latest_read_model(session_id)
        hb = stores.last_heartbeat()
        if pub is None:
            return JSONResponse({"session_id": session_id, "screen": "LOADING" if rec.controls.started else "EMPTY",
                                 "state": rec.state, "draft": _draft_view(rec)})
        data = json.loads(pub.payload_json)
        now = _now()
        if hb is None or now - hb > timedelta(seconds=15):
            data["screen"] = "DISCONNECTED"
            data["disconnected_note"] = ("The trading worker is not responding. Server-side supervision resumes when "
                                         "it restarts; positions are never assumed closed.")
        elif data.get("state") != "COMPLETED" and now - pub.published_at > pub.stale_after:
            data["screen"] = "STALE"
        data["published_at"] = pub.published_at.isoformat()
        return JSONResponse(data)

    @app.get("/api/notifications")
    def notifications(actor: str = Depends(auth)) -> list:
        return [{"notification_id": nid, "level": n.level, "title": n.title, "message": n.message,
                 "created_at": n.created_at.isoformat(), "session_id": n.session_id, "code": n.code}
                for nid, n in stores.notifications(None, limit=50)]

    @app.get("/api/history")
    def history(mode: Mode, market_type: MarketType | None = None, trading_style: TradingStyle | None = None,
                provider: Provider | None = None, session_id: str | None = None, instrument: str | None = None,
                direction: Direction | None = None, limit: int = Query(500, le=5000),
                actor: str = Depends(auth)) -> dict:
        q = HistoryQuery(mode=mode, market_type=market_type, trading_style=trading_style, provider=provider,
                         session_id=session_id, instrument=instrument, direction=direction, limit=limit)
        rows: list[HistoryRow] = []
        by_ccy: dict[str, list[HistoryRow]] = {}
        for rec in stores.list_sessions():
            c = rec.config
            if c.mode is not mode or (market_type and c.market_type is not market_type) or (
                    trading_style and c.trading_style is not trading_style) or (provider and c.provider is not provider) or (
                    session_id and rec.session_id != session_id):
                continue
            env = BrokerEnvironment.SIMULATED if mode in (Mode.PAPER, Mode.RESEARCH_SIMULATION) else BrokerEnvironment.DEMO
            for t in stores.realised_trades(rec.session_id):
                if instrument and t.canonical_symbol != instrument or (direction and t.direction is not direction):
                    continue
                costs = sum((x.amount for x in t.costs), Money.zero(t.gross_pnl.currency))
                row = HistoryRow(mode=mode, environment=env, provider=c.provider, market_type=c.market_type,
                                 trading_style=c.trading_style, session_id=rec.session_id, position_id=t.position_id,
                                 canonical_symbol=t.canonical_symbol, direction=t.direction, quantity=t.quantity,
                                 entry_price=t.entry_price, exit_price=t.exit_price, opened_at=t.opened_at,
                                 closed_at=t.closed_at, gross_pnl=t.gross_pnl, costs=costs, net_pnl=t.net_pnl,
                                 confirmed_by_broker=t.confirmed_by_broker)
                rows.append(row)
                by_ccy.setdefault(t.gross_pnl.currency, []).append(row)
        rows.sort(key=lambda r: r.closed_at, reverse=True)
        totals = []
        for ccy, rs in by_ccy.items():
            net = sum((r.net_pnl for r in rs), Money.zero(ccy))
            totals.append(HistoryTotals(mode=mode, currency=ccy, trades=len(rs),
                                        wins=sum(1 for r in rs if r.net_pnl.amount > 0),
                                        losses=sum(1 for r in rs if r.net_pnl.amount < 0), net_pnl=net,
                                        fees=sum((r.costs for r in rs), Money.zero(ccy))).model_dump(mode="json"))
        return {"query": q.model_dump(mode="json"), "rows": [r.model_dump(mode="json") for r in rows[:limit]],
                "totals": totals, "truncated": len(rows) > limit,
                "label": f"{mode} results only - never combined with other modes"}

    @app.get("/api/audit")
    def audit_log(session_id: str | None = None, actor: str = Depends(auth)) -> list:
        return stores.audit_log(session_id, 200)

    @app.exception_handler(Exception)
    async def _err(request: Request, exc: Exception) -> JSONResponse:  # never leak secrets in errors
        from backend.security.redaction import redact_text
        return JSONResponse({"detail": f"{type(exc).__name__}: {redact_text(str(exc))[:300]}"}, status_code=500)

    return app


def _draft_view(rec: SessionRecord) -> dict:
    cfg = rec.config
    return {"session_id": rec.session_id, "version": rec.version, "state": rec.state,
            "config": cfg.model_dump(mode="json"), "updated_at": _now().isoformat(),
            "started": rec.controls.started, "blockers": list(rec.blockers),
            "target_ending_equity": str(cfg.initial_budget + cfg.target_net_profit),
            "account_currency": cfg.account_currency}


_ = (Decimal, config_diff)
