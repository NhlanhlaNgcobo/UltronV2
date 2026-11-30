"""WP-X: T14, T15, T22 and scenarios S1-S5, S7 against the real engine,
SQLite stores and the paper simulator (with fault-injection wrappers)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.accounting.forex import ForexValuation
from backend.accounting.ledger import InMemorySessionLedger
from backend.accounting.target_monitor import freeze_target
from backend.brokers.base import (
    DealInfo,
    OrderRequest,
    OrderResult,
    PositionInfo,
    ProtectionSpec,
    Quote,
    netting_entry_permitted,
)
from backend.brokers.paper.fixtures import paper_instrument_specs
from backend.brokers.paper.policy import FillPolicy
from backend.brokers.paper.simulator import PaperSimulator
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    Direction,
    ExitReason,
    MarketType,
    Mode,
    OrderIntent,
    OrderOutcome,
    OrderType,
    Ownership,
    PositionStatus,
    Provider,
    SessionState,
    TradingStyle,
)
from backend.core.errors import LeaseLostError
from backend.core.ids import new_session_id
from backend.core.lease import execution_lease_scope
from backend.core.money import Money
from backend.core.state import SessionControls
from backend.execution.base import CommandPriority, IntentStatus, ReconcileReason, ReservationRefusal
from backend.execution.engine import ExecutionEngine
from backend.persistence.ports import SessionRecord
from backend.persistence.sqlite_store import SqliteStores, make_store_engine
from backend.strategies.base import StrategyKey

UTC = timezone.utc
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
USD = "USD"


class Harness:
    def __init__(self, tmp_path, cfg) -> None:
        self.now = T0
        self.sid = new_session_id()
        self.stores = SqliteStores(make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 'x.db').as_posix()}"))
        self.stores.create(SessionRecord(session_id=self.sid, config=cfg, state=SessionState.DRAFT, version=1,
                                         created_at=T0, controls=SessionControls(started=False, entries_paused=False,
                                                                                 stop_requested=None,
                                                                                 stop_requested_at=None,
                                                                                 emergency=False)))
        self.sim = PaperSimulator(account_id=f"sim-{self.sid}", session_id=self.sid, account_currency=USD,
                                  initial_balance=Decimal("10000"), specs=paper_instrument_specs("x"),
                                  fill_policy=FillPolicy(policy_id="t", latency_ms=0), seed=3)
        self.spec = self.sim._specs_by_symbol["EURUSD"]  # noqa: SLF001
        target = freeze_target(session_id=self.sid, currency=USD, allocation=Money(Decimal("100"), USD),
                               target_net_profit=Money(Decimal("100"), USD),
                               maximum_session_loss=Money(Decimal("50"), USD), frozen_at=T0)
        self.ledger = InMemorySessionLedger(target=target, instruments={self.spec.broker_instrument_id: self.spec},
                                            valuation=ForexValuation(), converter=self.sim.converter,
                                            clock=lambda: self.now)
        self.engine = self.make_engine(self.sim)
        self.fence = self.stores.acquire(self.engine.scope, "worker-1", timedelta(minutes=5), T0)
        self.engine.fence = self.fence
        self.sim.set_event_handler(self.engine.on_event)

    def make_engine(self, handle) -> ExecutionEngine:
        return ExecutionEngine(
            session_id=self.sid, mode=Mode.RESEARCH_SIMULATION, provider=Provider.SIMULATED,
            environment=BrokerEnvironment.SIMULATED, handle=handle, stores=self.stores, ledger=self.ledger,
            strategy_key=StrategyKey(market_type=MarketType.FOREX, trading_style=TradingStyle.SCALPING,
                                     provider=Provider.SIMULATED, strategy_version="eurusd-baseline@1",
                                     model_version="none"),
            account_currency=USD, clock=lambda: self.now)

    async def quote(self, bid: str, ask: str, dt: int = 1) -> None:
        self.now = self.now + timedelta(seconds=dt)
        await self.sim.on_quote(Quote(instrument_id=self.spec.broker_instrument_id, bid=Decimal(bid), ask=Decimal(ask),
                                      time=self.now, received_at=self.now))

    def entry(self, qty: str = "1000", loss: str = "0.60", direction: Direction = Direction.LONG,
              capacity: str = "1.00"):
        tpl = OrderRequest(client_order_id="PENDING", session_id=self.sid, account_id=self.sim.account.account_id,
                           instrument_id=self.spec.broker_instrument_id, canonical_symbol="EURUSD",
                           intent=OrderIntent.OPEN, direction=direction, order_type=OrderType.MARKET,
                           quantity=Decimal(qty), created_at=self.now,
                           protection=ProtectionSpec(stop_loss_distance=Decimal("0.00100")))
        return self.engine.submit_entry(
            request_template=tpl, canonical_symbol="EURUSD", planned_loss=Money(Decimal(loss), USD), margin=None,
            notional=Money(Decimal("1080"), USD), loss_capacity=Money(Decimal(capacity), USD), max_open_reservations=3,
            max_notional=None, decision_id="d", decision_reference_price=Decimal("1.08010"), fence=self.fence,
            now=self.now)


@pytest.fixture
def h(tmp_path, forex_demo_config) -> Harness:
    return Harness(tmp_path, forex_demo_config)


@pytest.mark.scenario(1)
async def test_s1_two_simultaneous_signals_cannot_overspend(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    a = h.entry(loss="0.60")
    b = h.entry(loss="0.60")
    assert not isinstance(a, ReservationRefusal)
    assert isinstance(b, ReservationRefusal) and b.code == "LOSS_ALLOWANCE_EXHAUSTED"


class LostResponse:
    """The broker accepts the order but the response is lost (S2)."""

    def __init__(self, inner: PaperSimulator) -> None:
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def place_order(self, request: OrderRequest) -> OrderResult:
        await self.inner.place_order(request)
        raise TimeoutError("response lost")


@pytest.mark.scenario(2)
@pytest.mark.acceptance(22)
async def test_s2_t22_lost_response_is_reconciled_not_duplicated(h: Harness) -> None:
    lossy = LostResponse(h.sim)
    h.engine = h.make_engine(lossy)
    h.engine.fence = h.fence
    h.sim.set_event_handler(None)  # events lost too: only reconciliation can find the order
    await h.quote("1.08000", "1.08010")
    sub = h.entry()
    await h.engine.dispatch(h.fence, h.now)
    intent = h.stores.get_intent(sub.intent.intent_id)
    assert intent.status is IntentStatus.UNKNOWN  # a timeout is not a rejection
    await h.quote("1.08000", "1.08010")  # the order fills at the broker meanwhile
    res = await h.engine.reconcile(ReconcileReason.UNKNOWN_OUTCOME, h.fence, h.now, T0)
    intent = h.stores.get_intent(sub.intent.intent_id)
    assert intent.status is IntentStatus.FILLED and sub.intent.intent_id in res.resolved_intents
    assert len(await h.sim.open_positions()) == 1  # no duplicate entry was sent
    assert len(h.stores.dispatchable(h.engine.scope)) == 0


@pytest.mark.acceptance(22)
async def test_t22_unknown_entry_retried_only_after_absence_proven(h: Harness) -> None:
    class NeverArrives(LostResponse):
        async def place_order(self, request):
            raise TimeoutError("never reached the broker")

    h.engine = h.make_engine(NeverArrives(h.sim))
    h.engine.fence = h.fence
    await h.quote("1.08000", "1.08010")
    sub = h.entry()
    await h.engine.dispatch(h.fence, h.now)
    await h.quote("1.08000", "1.08010")
    res = await h.engine.reconcile(ReconcileReason.UNKNOWN_OUTCOME, h.fence, h.now, T0)
    assert h.stores.get_intent(sub.intent.intent_id).status is IntentStatus.RESOLVED_NOT_FOUND
    assert res.entries_may_resume
    assert h.stores.committed(h.sid, USD) == Money.zero(USD)  # reservation released


@pytest.mark.scenario(3)
async def test_s3_crash_after_submission_reconciles_before_trading(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    sub = h.entry()
    claimed = h.stores.claim_for_dispatch(sub.intent.intent_id, h.fence, h.now)
    await h.sim.place_order(claimed.open_request)  # sent ... then the worker crashes
    await h.quote("1.08000", "1.08010")
    # restart: a new worker takes over and builds a new engine over the same stores
    h.now += timedelta(minutes=10)
    new_fence = h.stores.acquire(h.engine.scope, "worker-2", timedelta(minutes=5), h.now)
    assert new_fence is not None and new_fence.fencing_token > h.fence.fencing_token
    engine2 = h.make_engine(h.sim)
    engine2.fence = new_fence
    res = await engine2.reconcile(ReconcileReason.OWNERSHIP_CHANGE, new_fence, h.now, T0)
    assert h.stores.get_intent(sub.intent.intent_id).status is IntentStatus.FILLED
    assert res.observed.owned_open_positions == 1 and len(engine2.open_positions()) == 1


@pytest.mark.scenario(4)
async def test_s4_old_worker_cannot_dispatch_after_takeover(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    h.entry()
    h.now += timedelta(minutes=6)  # the old lease expired; a new worker takes over
    assert h.stores.acquire(h.engine.scope, "worker-2", timedelta(minutes=5), h.now) is not None
    with pytest.raises(LeaseLostError):
        await h.engine.dispatch(h.fence, h.now)
    with pytest.raises(LeaseLostError):
        h.entry()
    assert not await h.sim.open_positions()


@pytest.mark.scenario(5)
async def test_s5_partial_fill_after_cancel_is_protected_and_reconciled(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    sub = h.entry(qty="1000")
    await h.engine.dispatch(h.fence, h.now)
    i = h.stores.get_intent(sub.intent.intent_id)
    # the local side believes the order was cancelled ...
    i = h.stores.update_status(i.intent_id, IntentStatus.CANCELLED, expected_version=i.version, now=h.now)
    # ... but the broker fills it late
    await h.quote("1.08000", "1.08010")
    assert len(h.engine.open_positions()) == 1  # the late fill is booked and supervised
    assert h.stores.get_intent(sub.intent.intent_id).status is IntentStatus.CANCELLED  # terminal status kept
    fails = await h.engine.verify_protection(h.now, timedelta(seconds=10))
    assert not fails  # protection attached on the late fill
    res = await h.engine.reconcile(ReconcileReason.LATE_OR_INCONSISTENT_EVENT, h.fence, h.now, T0)
    assert res.observed.owned_open_positions == 1


@pytest.mark.scenario(7)
async def test_s7_stop_attachment_failure_blocks_and_flattens(h: Harness) -> None:
    class AmendFails(LostResponse):
        async def place_order(self, request):
            return await self.inner.place_order(request)

        async def amend_protection(self, position_id, protection):
            raise RuntimeError("amend rejected")

    h.engine = h.make_engine(AmendFails(h.sim))
    h.engine.fence = h.fence
    h.sim.set_event_handler(h.engine.on_event)
    await h.quote("1.08000", "1.08010")
    h.entry()
    await h.engine.dispatch(h.fence, h.now)
    await h.quote("1.08000", "1.08010")
    (pos,) = h.engine.open_positions()
    h.sim.drop_protection(pos.position_id)
    h.engine._positions[pos.position_id] = dataclasses.replace(pos, stop_loss=None)  # noqa: SLF001
    h.now += timedelta(seconds=11)
    fails = await h.engine.verify_protection(h.now, timedelta(seconds=10))
    assert fails and fails[0].failure_code == "STOP_MISSING_OR_TOO_CLOSE"
    intents = h.engine.flatten_all(ExitReason.PROTECTION_FAILURE, CommandPriority.EMERGENCY, h.fence, h.now)
    assert intents and intents[0].priority is CommandPriority.EMERGENCY
    await h.engine.dispatch(h.fence, h.now)
    assert h.engine.open_positions()  # exposure still reported until closure is verified
    await h.quote("1.08000", "1.08010")
    assert not h.engine.open_positions()


@pytest.mark.acceptance(14)
def test_t14_netting_cannot_reverse_or_merge() -> None:
    def pos(own: Ownership, d: Direction) -> PositionInfo:
        return PositionInfo(position_id="p", account_id="a", instrument_id="i", canonical_symbol="EURUSD",
                            direction=d, quantity=Decimal(1000), entry_price=Decimal("1.08"), opened_at=T0,
                            status=PositionStatus.OPEN, ownership=own)

    assert not netting_entry_permitted(AccountPositionMode.NETTING, "i", Direction.SHORT,
                                       [pos(Ownership.SESSION_OWNED, Direction.LONG)]).allowed
    assert not netting_entry_permitted(AccountPositionMode.NETTING, "i", Direction.LONG,
                                       [pos(Ownership.UNRELATED, Direction.LONG)]).allowed
    assert netting_entry_permitted(AccountPositionMode.HEDGING, "i", Direction.SHORT,
                                   [pos(Ownership.SESSION_OWNED, Direction.LONG)]).allowed


@pytest.mark.acceptance(15)
async def test_t15_unrelated_manual_positions_are_untouched(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    manual = OrderRequest(client_order_id="MANUAL-1", session_id="manual", account_id=h.sim.account.account_id,
                          instrument_id=h.spec.broker_instrument_id, canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
                          direction=Direction.SHORT, order_type=OrderType.MARKET, quantity=Decimal(2000), created_at=h.now)
    await h.sim.place_order(manual)
    await h.quote("1.08000", "1.08010")
    h.entry()
    await h.engine.dispatch(h.fence, h.now)
    await h.quote("1.08000", "1.08010")
    res = await h.engine.reconcile(ReconcileReason.PERIODIC, h.fence, h.now, T0)
    assert res.observed.owned_open_positions == 1
    h.engine.flatten_all(ExitReason.USER_REQUEST, CommandPriority.PROTECTIVE, h.fence, h.now)
    await h.engine.dispatch(h.fence, h.now)
    await h.quote("1.08000", "1.08010")
    remaining = await h.sim.open_positions()
    assert len(remaining) == 1 and remaining[0].client_order_id == "MANUAL-1"
    assert h.ledger.snapshot(h.now).closed_trades == 1  # manual P&L never enters the session


async def test_unknown_close_is_never_resent(h: Harness) -> None:
    await h.quote("1.08000", "1.08010")
    h.entry()
    await h.engine.dispatch(h.fence, h.now)
    await h.quote("1.08000", "1.08010")
    (pos,) = h.engine.open_positions()

    class CloseTimesOut(LostResponse):
        async def close_position(self, *a, **k):
            await self.inner.close_position(*a, **k)
            raise TimeoutError("close response lost")

    eng = h.make_engine(CloseTimesOut(h.sim))
    eng.fence = h.fence
    eng._positions = dict(h.engine._positions)  # noqa: SLF001
    h.sim.set_event_handler(eng.on_event)
    eng.close_position(pos.position_id, ExitReason.USER_REQUEST, CommandPriority.PROTECTIVE, h.fence, h.now)
    out = await eng.dispatch(h.fence, h.now)
    assert out[0].intent.status is IntentStatus.UNKNOWN
    await h.quote("1.08000", "1.08010")  # the close actually filled
    await eng.reconcile(ReconcileReason.UNKNOWN_OUTCOME, h.fence, h.now, T0)
    assert not eng.open_positions()
    assert eng.unresolved_count() == 0
    assert not h.stores.dispatchable(eng.scope)  # nothing was re-queued
