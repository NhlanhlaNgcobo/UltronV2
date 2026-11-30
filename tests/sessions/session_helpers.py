"""Builders for session-runtime tests (paper market account + simulator)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from backend.brokers.paper.market_data import PaperBrokerAdapter, PaperSimulatorFactory, ReadOnlyMarketDataWrapper
from backend.brokers.paper.policy import FillPolicy
from backend.config.schema import ExecutionPolicy, FilterSettings, RiskSettings, ScheduleSettings, SessionConfig
from backend.core.clock import ManualClock
from backend.core.enums import Direction, MarketType, Mode, Provider, SessionState, TradingStyle
from backend.core.ids import new_session_id
from backend.core.state import SessionControls
from backend.persistence.ports import CommandState, ControlCommandRecord, SessionRecord, WorkerCommandKind
from backend.persistence.sqlite_store import SqliteStores, make_store_engine
from backend.sessions.runtime import SessionRuntime

START = datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc)  # Wednesday 08:00 New York


def forex_config(mode: Mode = Mode.RESEARCH_SIMULATION, **over) -> SessionConfig:
    base = dict(
        market_type=MarketType.FOREX, trading_style=TradingStyle.SCALPING, provider=Provider.SIMULATED, mode=mode,
        connection_id="paper", account_id="paper-fx-USD", account_currency="USD", initial_budget=Decimal("100.00"),
        target_net_profit=Decimal("100.00"), duration_hours=72, maximum_session_loss=Decimal("50.00"),
        allowed_instruments=("EURUSD",), allowed_directions=(Direction.LONG, Direction.SHORT),
        maximum_effective_leverage=Decimal("30"),
        risk=RiskSettings(max_risk_per_trade=Decimal("2.00"), slippage_allowance_bps=Decimal("0.5")),
        execution=ExecutionPolicy(max_holding_minutes=15, cooldown_seconds_after_exit=60, max_entries_per_hour=6),
        schedule=ScheduleSettings(market_timezone="America/New_York", entry_window_start=time(3, 0),
                                  entry_window_end=time(15, 30), daily_flatten_time=time(16, 45)),
        filters=FilterSettings(max_spread_pips=Decimal("1.5")), strategy_version="eurusd-baseline@1")
    base.update(over)
    return SessionConfig(**base)


async def build_runtime(tmp_path, cfg: SessionConfig, *, start: datetime = START, wrap_execution=None):
    clock = ManualClock(start)
    stores = SqliteStores(make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 's.db').as_posix()}"))
    sid = new_session_id()
    rec = SessionRecord(session_id=sid, config=cfg, state=SessionState.DRAFT, version=1, created_at=start,
                        controls=SessionControls(started=False, entries_paused=False, stop_requested=None,
                                                 stop_requested_at=None, emergency=False))
    stores.create(rec)
    rec = stores.save_draft(dataclasses.replace(rec, state=SessionState.PREFLIGHT), 1, start)
    rec = stores.save_draft(dataclasses.replace(rec, state=SessionState.READY), rec.version, start)
    adapter = PaperBrokerAdapter(seed=11)
    market = await adapter.select_account(cfg.account_id)
    sim = await PaperSimulatorFactory().create_execution_session(
        session_id=sid, config=cfg, market_data=ReadOnlyMarketDataWrapper(market),
        fill_policy=FillPolicy(policy_id="default", latency_ms=250), seed=5)
    execution = wrap_execution(sim) if wrap_execution else sim
    rt = SessionRuntime(record=rec, stores=stores, market=market, execution=execution, clock=clock.now,
                        worker_id="w1", broker_name="UltronV2 simulator", data_source_label="SYNTHETIC")
    await market.tick(clock.now())
    await rt.start(clock.now())
    return rt, clock, stores, sim


async def run(rt, clock, seconds: int, step: int = 5) -> None:
    for _ in range(seconds // step):
        clock.advance(timedelta(seconds=step))
        await rt.cycle(clock.now())


def command(stores, sid: str, kind: WorkerCommandKind, at: datetime, payload: str = "{}") -> None:
    stores.append_command(ControlCommandRecord(command_id=f"c-{kind}-{at.timestamp()}", kind=kind, session_id=sid,
                                               actor="user", payload_json=payload, created_at=at,
                                               state=CommandState.PENDING, result_json=None, applied_at=None,
                                               error_code=None))
