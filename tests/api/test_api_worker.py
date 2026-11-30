"""WP-F: T4, T21, S14 and the Settings vault through the HTTP API, with the
worker running in a background thread (as it would in its own process)."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.app.api import create_app
from backend.app.registry import AdapterRegistry
from backend.app.worker import Worker
from backend.brokers.base import ConnectionEvent
from backend.core.enums import ConnectionEventKind
from backend.persistence.sqlite_store import SqliteStores, make_store_engine
from backend.security.credentials import CredentialVault
from backend.security.secrets import SecretBox

TOKEN = "test-token-123"
H = {"Authorization": f"Bearer {TOKEN}"}


def utc() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_SQLITE_SYNCHRONOUS", "NORMAL")
    engine = make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 'api.db').as_posix()}")
    stores = SqliteStores(engine)
    vault = CredentialVault(engine, SecretBox(Fernet.generate_key()))
    registry = AdapterRegistry(stores=stores, vault=vault, clock=utc)
    worker = Worker(stores=stores, registry=registry, clock=utc, worker_id="w-test")
    stop = threading.Event()

    def loop() -> None:
        async def run() -> None:
            while not stop.is_set():
                await worker.tick(utc())
                await asyncio.sleep(0.1)
        asyncio.run(run())

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    app = create_app(stores=stores, vault=vault, registry=registry, api_token=TOKEN, command_timeout=15)
    client = TestClient(app)
    yield client, stores, worker
    stop.set()
    t.join(timeout=10)


def _config(**over) -> dict:
    cfg = {
        "market_type": "FOREX", "trading_style": "SCALPING", "provider": "SIMULATED", "mode": "PAPER",
        "connection_id": "paper", "account_id": "paper-fx-USD", "account_currency": "USD",
        "initial_budget": "100.00", "target_net_profit": "100.00", "duration_hours": 72,
        "maximum_session_loss": "50.00", "allowed_instruments": ["EURUSD"], "allowed_directions": ["LONG", "SHORT"],
        "maximum_effective_leverage": "30",
        "risk": {"max_risk_per_trade": "2.00", "slippage_allowance_bps": "0.5"},
        "execution": {"max_holding_minutes": 15},
        "schedule": {"market_timezone": "America/New_York", "entry_window_start": "00:05",
                     "entry_window_end": "15:30", "daily_flatten_time": "16:45"},
        "filters": {"max_spread_pips": "1.5"}, "strategy_version": "eurusd-baseline@1",
    }
    cfg.update(over)
    return cfg


def test_auth_required_and_live_refused(env) -> None:
    client, *_ = env
    assert client.get("/api/catalogue").status_code == 401
    assert client.get("/api/catalogue", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/health").json()["live_trading_enabled"] is False
    r = client.post("/api/sessions", json=_config(mode="LIVE"), headers=H)
    assert r.status_code in (400, 422)  # refused by the API or already by the config schema
    modes = {m["mode"]: m for m in client.get("/api/catalogue", headers=H).json()["modes"]}
    assert modes["LIVE"]["enabled"] is False


@pytest.mark.acceptance(4)
def test_t4_switching_style_does_not_change_risk_limits(env) -> None:
    client, *_ = env
    d = client.post("/api/sessions", json=_config(), headers=H).json()
    r = client.patch(f"/api/sessions/{d['session_id']}/draft",
                     json={"changes": {"trading_style": "INTRADAY"}, "expected_version": d["version"]}, headers=H).json()
    assert [c["path"] for c in r["diff"]] == ["trading_style"]
    assert r["risk_changes"] == []
    assert r["draft"]["config"]["risk"] == d["config"]["risk"]
    assert r["draft"]["config"]["maximum_session_loss"] == d["config"]["maximum_session_loss"]


def test_settings_vault_is_write_only(env) -> None:
    client, *_ = env
    r = client.put("/api/settings/credentials", json={"provider": "BINANCE", "environment": "DEMO", "name": "api_key",
                                                      "value": "AbCdEfGh1234567890zzzz"}, headers=H)
    assert r.status_code == 200 and r.json()["hint"].endswith("zzzz")
    listed = client.get("/api/settings/credentials", headers=H).json()
    assert "AbCdEfGh" not in str(listed)
    assert client.put("/api/settings/credentials", json={"provider": "BINANCE", "environment": "DEMO",
                                                         "name": "withdrawal_key", "value": "x"}, headers=H).status_code == 400
    audit = client.get("/api/audit", headers=H).json()
    assert audit and "AbCdEfGh" not in str(audit)


@pytest.mark.scenario(14)
def test_s14_closing_the_browser_cannot_interrupt_supervision(env) -> None:
    client, stores, worker = env
    d = client.post("/api/sessions", json=_config(mode="RESEARCH_SIMULATION"), headers=H).json()
    sid = d["session_id"]
    pf = client.post(f"/api/sessions/{sid}/preflight", headers=H).json()
    assert pf["issues"] is not None
    st = client.post(f"/api/sessions/{sid}/start", headers=H).json()
    if not st["started"]:
        pytest.skip(f"market closed for this wall-clock time: {[i['code'] for i in st['preflight']['issues']]}")
    # The "browser" goes away: no API calls at all for a while.
    beat = stores.last_heartbeat()
    time.sleep(2.5)
    assert stores.last_heartbeat() > beat  # the worker keeps supervising on its own
    rm = stores.latest_read_model(sid)
    assert rm is not None
    # "Reload": the dashboard is served from the worker-published model.
    dash = client.get(f"/api/sessions/{sid}/dashboard", headers=H).json()
    assert dash["session_id"] == sid and dash["mode"] == "RESEARCH_SIMULATION"
    # Stop through the API -> the worker flattens and completes.
    client.post(f"/api/sessions/{sid}/stop", headers=H)
    for _ in range(100):
        if stores.get(sid).state.value == "COMPLETED":
            break
        time.sleep(0.2)
    assert stores.get(sid).state.value == "COMPLETED"


@pytest.mark.acceptance(21)
def test_t21_reconnect_or_token_refresh_never_creates_workers(env) -> None:
    client, stores, worker = env
    d = client.post("/api/sessions", json=_config(mode="RESEARCH_SIMULATION"), headers=H).json()
    sid = d["session_id"]
    st = client.post(f"/api/sessions/{sid}/start", headers=H).json()
    if not st["started"]:
        pytest.skip("market closed for this wall-clock time")
    before = dict(worker.runtimes)
    rt = before[sid]
    for kind in (ConnectionEventKind.TOKEN_REFRESHED, ConnectionEventKind.DISCONNECTED, ConnectionEventKind.CONNECTED):
        asyncio.run(worker._route_event(ConnectionEvent(kind=kind, occurred_at=utc(),  # noqa: SLF001
                                                        account_id=rt.execution.account.account_id)))
    assert set(worker.runtimes) == set(before) and worker.runtimes[sid] is rt  # same single runtime
    assert rt._needs_reconcile  # noqa: SLF001 - reconnect forces reconciliation before entries
    client.post(f"/api/sessions/{sid}/stop", headers=H)


_ = Decimal
