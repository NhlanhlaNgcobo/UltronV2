"""WP-D: T1, T2, T24, S8 plus controls and evidence no-trade mode."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from backend.brokers.base import OrderRequest, ProtectionSpec
from backend.brokers.paper.market_data import PaperMarketAccount
from backend.config.schema import PreflightCode, RiskSettings
from backend.core.enums import (
    DecisionOutcome,
    Direction,
    MarketType,
    Mode,
    NoTradeReason,
    OrderIntent,
    OrderType,
    Provider,
    SessionEndReason,
    SessionOutcome,
    SessionState,
    TradingStyle,
)
from backend.core.ids import make_client_order_id, session_label
from backend.persistence.ports import WorkerCommandKind
from backend.sessions.preflight import PreflightInputs, run_preflight
from backend.strategies.baselines import spec_for_version

from session_helpers import START, build_runtime, command, forex_config, run  # type: ignore[import-not-found]


async def _preflight(cfg, account_id: str):
    acct = PaperMarketAccount(account_id)
    await acct.tick(START)
    specs = await acct.resolve_instruments(list(cfg.allowed_instruments) + ["EURUSD", "USDZAR"])
    await acct.subscribe_quotes([s.broker_instrument_id for s in specs.values()])
    await acct.tick(START)
    quotes = {s.broker_instrument_id: acct.last_quote(s.broker_instrument_id) for s in specs.values()}
    return run_preflight(PreflightInputs(
        config=cfg, now=START, account=acct.account, capabilities=await acct.capabilities(), specs=specs,
        quotes={k: v for k, v in quotes.items() if v}, account_snapshot=await acct.account_snapshot(),
        research_spec=spec_for_version(cfg.strategy_version or "", cfg.trading_style)))


@pytest.mark.acceptance(2)
async def test_t2_forex_requires_a_forex_account() -> None:
    res = await _preflight(forex_config(Mode.PAPER), "paper-crypto-USDT")
    codes = {i.code for i in res.blockers}
    assert PreflightCode.ACCOUNT_MARKET_MISMATCH in codes and not res.passed
    ok = await _preflight(forex_config(Mode.PAPER), "paper-fx-USD")
    assert PreflightCode.ACCOUNT_MARKET_MISMATCH not in {i.code for i in ok.issues}


@pytest.mark.acceptance(1)
async def test_t1_crypto_spot_rules_unchanged() -> None:
    from pydantic import ValidationError

    crypto = dict(market_type=MarketType.CRYPTO_SPOT, account_id="paper-crypto-USDT", account_currency="USDT",
                  allowed_instruments=("BTCUSDT",), maximum_effective_leverage=None,
                  strategy_version="btcusdt-baseline@1", filters=None)
    with pytest.raises(ValidationError, match="long-only"):
        forex_config(Mode.PAPER, allowed_directions=(Direction.LONG, Direction.SHORT), **crypto)
    with pytest.raises(ValidationError):
        forex_config(Mode.PAPER, allowed_directions=(Direction.LONG,), **{**crypto, "maximum_effective_leverage": Decimal("5")})
    long_only = forex_config(Mode.PAPER, allowed_directions=(Direction.LONG,), **crypto)
    res = await _preflight(long_only, "paper-crypto-USDT")
    assert PreflightCode.DIRECTION_NOT_SUPPORTED not in {i.code for i in res.issues}
    assert PreflightCode.ACCOUNT_MARKET_MISMATCH not in {i.code for i in res.issues}
    assert long_only.effective_leverage_cap() == Decimal(1)  # unleveraged spot


async def test_ten_dollar_forex_at_1x_is_blocked_with_explanation() -> None:
    cfg = forex_config(Mode.PAPER, initial_budget=Decimal("10.00"), maximum_session_loss=Decimal("10.00"),
                       maximum_effective_leverage=None,
                       risk=RiskSettings(max_risk_per_trade=Decimal("1.00"), slippage_allowance_bps=Decimal("1")))
    res = await _preflight(cfg, "paper-fx-USD")
    blockers = {i.code for i in res.blockers}
    assert PreflightCode.LEVERAGE_CAP_EXCEEDED in blockers or PreflightCode.BELOW_MINIMUM_VOLUME in blockers
    assert any("never raised automatically" in (i.next_action or "") for i in res.blockers)
    assert res.review.target_ending_equity.amount == Decimal("110.00")


async def test_paper_mode_runs_in_insufficient_evidence_no_trade_mode(tmp_path) -> None:
    rt, clock, stores, sim = await build_runtime(tmp_path, forex_config(Mode.PAPER))
    await run(rt, clock, 25 * 60, step=5)
    assert rt.record.state is SessionState.RUNNING
    assert not await sim.open_positions()
    decs = stores.recent_decisions(rt.sid, 500)
    assert decs and all(d.outcome is DecisionOutcome.NO_TRADE for d in decs)
    dash = rt.dashboard(clock.now())
    assert any(b.kind.value == "INSUFFICIENT_EVIDENCE" for b in dash.banners)
    assert dash.readiness_flags.live_permitted is False and dash.readiness_flags.model_valid is False


@pytest.mark.acceptance(24)
async def test_t24_protective_exits_do_not_need_a_prediction(tmp_path) -> None:
    """PAPER mode: the evidence gate blocks every entry, yet a session-owned
    position is still closed by the max-holding rule."""
    rt, clock, stores, sim = await build_runtime(tmp_path, forex_config(Mode.PAPER))
    await run(rt, clock, 60, step=5)
    spec = sim._specs_by_symbol["EURUSD"]  # noqa: SLF001
    seq = stores.reserve_order_seq(rt.sid, rt.fence, clock.now())
    await sim.place_order(OrderRequest(
        client_order_id=make_client_order_id(rt.sid, seq), session_id=rt.sid, account_id=sim.account.account_id,
        instrument_id=spec.broker_instrument_id, canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
        direction=Direction.LONG, order_type=OrderType.MARKET, quantity=Decimal(1000), created_at=clock.now(),
        label=session_label(rt.sid), protection=ProtectionSpec(stop_loss_distance=Decimal("0.0100"))))
    await run(rt, clock, 10, step=5)
    assert len(await sim.open_positions()) == 1
    command(stores, rt.sid, WorkerCommandKind.PAUSE_ENTRIES, clock.now())  # reconcile adopts it
    await run(rt, clock, 70, step=5)
    assert len(rt.engine.open_positions()) == 1
    await run(rt, clock, 16 * 60, step=5)  # max holding 15 minutes
    assert not await sim.open_positions()


async def test_controls_pause_resume_and_stop(tmp_path) -> None:
    rt, clock, stores, sim = await build_runtime(tmp_path, forex_config())
    command(stores, rt.sid, WorkerCommandKind.PAUSE_ENTRIES, clock.now())
    await run(rt, clock, 10)
    assert rt.record.state is SessionState.PAUSED_ENTRIES
    command(stores, rt.sid, WorkerCommandKind.RESUME_ENTRIES, clock.now())
    await run(rt, clock, 10)
    assert rt.record.state is SessionState.RUNNING
    command(stores, rt.sid, WorkerCommandKind.EMERGENCY_STOP, clock.now())
    await run(rt, clock, 60)
    assert rt.record.state is SessionState.COMPLETED
    assert rt.record.outcome is SessionOutcome.EMERGENCY_STOPPED
    command(stores, rt.sid, WorkerCommandKind.RESUME_ENTRIES, clock.now())
    await run(rt, clock, 10)
    assert rt.record.controls.stop_requested is SessionEndReason.EMERGENCY_STOP  # latch never cleared


class Disconnectable:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.down = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def close_position(self, *a, **k):
        if self.down:
            raise ConnectionError("disconnected")
        return await self.inner.close_position(*a, **k)

    async def reconcile(self, *a, **k):
        if self.down:
            raise ConnectionError("disconnected")
        return await self.inner.reconcile(*a, **k)


@pytest.mark.scenario(8)
async def test_s8_expiry_during_disconnect_stays_exit_pending_until_verified_flat(tmp_path) -> None:
    holder = {}

    def wrap(sim):
        holder["w"] = Disconnectable(sim)
        return holder["w"]

    cfg = forex_config(Mode.PAPER, duration_hours=1)
    rt, clock, stores, sim = await build_runtime(tmp_path, cfg, wrap_execution=wrap)
    spec = sim._specs_by_symbol["EURUSD"]  # noqa: SLF001
    await run(rt, clock, 30, step=5)
    seq = stores.reserve_order_seq(rt.sid, rt.fence, clock.now())
    await sim.place_order(OrderRequest(
        client_order_id=make_client_order_id(rt.sid, seq), session_id=rt.sid, account_id=sim.account.account_id,
        instrument_id=spec.broker_instrument_id, canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
        direction=Direction.LONG, order_type=OrderType.MARKET, quantity=Decimal(1000), created_at=clock.now(),
        label=session_label(rt.sid), protection=ProtectionSpec(stop_loss_distance=Decimal("0.0200"))))
    await run(rt, clock, 70, step=5)
    assert len(rt.engine.open_positions()) == 1
    holder["w"].down = True
    clock.set(rt.record.deadline + timedelta(seconds=5))
    for _ in range(40):
        clock.advance(timedelta(seconds=15))
        try:
            await rt.cycle(clock.now())
        except ConnectionError:
            pass
    assert rt.record.controls.stop_requested is SessionEndReason.DEADLINE_REACHED
    assert rt.record.state in (SessionState.EXIT_PENDING, SessionState.STOPPING)
    assert rt.record.state is not SessionState.COMPLETED  # never reported flat while exposure is unverified
    assert len(await sim.open_positions()) == 1
    holder["w"].down = False
    await run(rt, clock, 180, step=15)
    assert not await sim.open_positions()
    assert rt.record.state is SessionState.COMPLETED
    assert rt.record.outcome is SessionOutcome.DEADLINE_REACHED


_ = (NoTradeReason, Provider, TradingStyle)
