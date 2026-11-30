"""Smoke tests for the contract revisions made after the architecture review
(frozen; owned by the architect)."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Sequence
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from backend.accounting.base import (
    CostEntry,
    FrozenTarget,
    PositionValuation,
    RealisedTrade,
    SessionEquitySnapshot,
    SessionLedger,
)
from backend.brokers.base import (
    AccountSnapshot,
    BrokerAccountSession,
    BrokerAdapter,
    CapabilityRequirement,
    DealInfo,
    MarginRule,
    MarginTier,
    OrderHistoryInfo,
    OrderRequest,
    OrderResult,
    PositionInfo,
    ProtectionAmendment,
    ProtectionSpec,
    Quote,
    ReconciliationSnapshot,
    netting_entry_permitted,
    order_absence_proven,
)
from backend.config.schema import ScheduleSettings, SessionConfig
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    DealStatus,
    Direction,
    FigureSource,
    MarketType,
    Mode,
    OrderHistoryStatus,
    OrderIntent,
    OrderOutcome,
    OrderSide,
    OrderType,
    Ownership,
    PositionStatus,
    Provider,
    SessionEndReason,
    SessionState,
    TradingStyle,
)
from backend.core.errors import FloatNotAllowedError, InvalidStateTransitionError
from backend.core.ids import (
    CLIENT_ORDER_ID_PORTABLE_MAX_LEN,
    MAX_ORDER_SEQ,
    make_client_order_id,
    new_session_id,
    parse_client_order_id,
)
from backend.core.money import Money
from backend.core.safety import account_environment_permitted
from backend.core.state import SessionControls, assert_transition, can_transition, entries_permitted
from backend.persistence.ports import SessionStore, TradeStore
from backend.services.contracts import AdapterRegistry, ConnectionService, SessionService
from backend.services.dto import HistoryQuery, HistoryResult, HistoryTotals

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
S = SessionState


# -- network guard (Windows proactor loop, DNS, httpx) ---------------------------------


async def test_asyncio_connect_is_blocked() -> None:
    with pytest.raises(RuntimeError, match="blocked"):
        await asyncio.wait_for(asyncio.open_connection("192.0.2.1", 5035), timeout=5)


async def test_asyncio_dns_is_blocked() -> None:
    with pytest.raises(RuntimeError, match="blocked"):
        await asyncio.wait_for(asyncio.open_connection("demo.ctraderapi.com", 5035), timeout=5)


def test_sync_dns_is_blocked() -> None:
    with pytest.raises(RuntimeError, match="blocked"):
        socket.getaddrinfo("demo.ctraderapi.com", 5035)


async def test_httpx_async_is_blocked() -> None:
    import httpx

    def blocked(exc: BaseException) -> bool:
        if isinstance(exc, BaseExceptionGroup):
            return any(blocked(e) for e in exc.exceptions)
        return (isinstance(exc, RuntimeError) and "blocked" in str(exc)) or (
            exc.__cause__ is not None and blocked(exc.__cause__)
        ) or (exc.__context__ is not None and blocked(exc.__context__))

    async with httpx.AsyncClient(timeout=5) as client:
        with pytest.raises(BaseException) as info:
            await client.get("https://192.0.2.1/")
    assert blocked(info.value)


async def test_loopback_still_allowed() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"ok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    assert await reader.read(2) == b"ok"
    writer.close()
    server.close()
    await server.wait_closed()


# -- state machine wind-down latch --------------------------------------------------------


def test_stop_latch_forbids_reactivation() -> None:
    running = SessionControls(started=True)
    latched = running.latch(SessionEndReason.MAX_LOSS_REACHED, NOW)
    assert_transition(S.RUNNING, S.STOPPING, controls=latched)
    assert_transition(S.STOPPING, S.EXIT_PENDING, controls=latched)
    assert_transition(S.EXIT_PENDING, S.RECONCILING, controls=latched)
    for target in (S.RUNNING, S.PAUSED_ENTRIES, S.BLOCKED):
        with pytest.raises(InvalidStateTransitionError):
            assert_transition(S.RECONCILING, target, controls=latched)
    assert not entries_permitted(S.RUNNING, controls=latched)
    # a forced exit without a stop request resumes entries only via reconciliation
    assert not can_transition(S.EXIT_PENDING, S.RUNNING, controls=running)
    assert can_transition(S.RECONCILING, S.RUNNING, controls=running)
    # STOPPING / COMPLETED need the latch
    assert not can_transition(S.RUNNING, S.STOPPING, controls=running)
    assert not can_transition(S.RECONCILING, S.COMPLETED, controls=running)


# -- ids -------------------------------------------------------------------------------------


def test_client_order_id_fits_ig_limit() -> None:
    sid = new_session_id()
    coid = make_client_order_id(sid, MAX_ORDER_SEQ)
    assert len(coid) <= CLIENT_ORDER_ID_PORTABLE_MAX_LEN
    assert parse_client_order_id(coid) == (sid[:12], MAX_ORDER_SEQ)
    with pytest.raises(ValueError):
        make_client_order_id(sid, MAX_ORDER_SEQ + 1)


# -- float rejection across broker types -------------------------------------------------------


def _pos(**kw: object) -> PositionInfo:
    base: dict[str, object] = dict(
        position_id="p1", account_id="a", instrument_id="1", canonical_symbol="EURUSD",
        direction=Direction.LONG, quantity=Decimal("1000"), entry_price=Decimal("1.08"),
        opened_at=NOW, status=PositionStatus.OPEN,
    )
    base.update(kw)
    return PositionInfo(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "factory",
    [
        lambda: _pos(quantity=1000.5),
        lambda: _pos(entry_price=1.08),
        lambda: _pos(stop_loss=1.07),
        lambda: ProtectionSpec(stop_loss_distance=0.001),
        lambda: ProtectionAmendment(stop_loss=1.07),
        lambda: MarginRule(initial_margin_rate=0.0333),
        lambda: MarginTier(volume_up_to=Decimal("1"), margin_rate=0.02),
        lambda: Quote(instrument_id="1", bid=Decimal("1"), ask=Decimal("1.1"), time=NOW, received_at=NOW, bid_size=1.5),
        lambda: OrderResult(client_order_id=None, outcome=OrderOutcome.FILLED, received_at=NOW, average_fill_price=1.1),
        lambda: OrderHistoryInfo(order_id="o", account_id="a", instrument_id="1",
                                 status=OrderHistoryStatus.FILLED, updated_at=NOW, executed_quantity=1.0),
        lambda: AccountSnapshot(provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED,
                                account_id="a", currency="USD", cash_balance=Money.of("1", "USD"),
                                equity=None, margin_used=None, free_margin=None, as_of=NOW,
                                asset_balances={"BTC": 0.1}),
    ],
)
def test_broker_types_reject_floats(factory) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(FloatNotAllowedError):
        factory()


def test_account_snapshot_source_consistency() -> None:
    with pytest.raises(ValueError):
        AccountSnapshot(provider=Provider.CTRADER, environment=BrokerEnvironment.DEMO, account_id="a",
                        currency="USD", cash_balance=Money.of("10", "USD"), equity=Money.of("10", "USD"),
                        margin_used=None, free_margin=None, as_of=NOW)  # equity without a source


def test_order_request_protection_and_slippage_rules() -> None:
    sid = new_session_id()
    common = dict(client_order_id=make_client_order_id(sid, 1), session_id=sid, account_id="a",
                  instrument_id="1", canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
                  direction=Direction.LONG, quantity=Decimal("1000"), created_at=NOW)
    with pytest.raises(ValueError):  # absolute SL on MARKET without authoritative distance
        OrderRequest(order_type=OrderType.MARKET, protection=ProtectionSpec(stop_loss=Decimal("1.07")), **common)
    with pytest.raises(ValueError):  # MARKET_RANGE needs base price + slippage
        OrderRequest(order_type=OrderType.MARKET_RANGE, **common)
    OrderRequest(order_type=OrderType.MARKET,
                 protection=ProtectionSpec(stop_loss_distance=Decimal("0.0010")), **common)
    with pytest.raises(ValueError):
        OrderResult(client_order_id=None, outcome=OrderOutcome.UNKNOWN, received_at=NOW, sent_to_broker=False)


def test_deal_status_and_amendment() -> None:
    assert DealStatus.FILLED.is_execution and not DealStatus.REJECTED.is_execution
    with pytest.raises(ValueError):
        ProtectionAmendment(stop_loss=Decimal("1.07"), take_profit=Decimal("1.1"), clear_take_profit=True)
    DealInfo(deal_id="d", order_id=None, position_id=None, account_id="a", instrument_id="1",
             canonical_symbol="EURUSD", direction=Direction.LONG, side=OrderSide.BUY, is_closing=False,
             status=DealStatus.REJECTED, quantity=Decimal("0"), execution_price=Decimal("1.08"), executed_at=NOW)


# -- netting / reconciliation helpers ------------------------------------------------------------


def test_netting_gate() -> None:
    manual = _pos(ownership=Ownership.UNRELATED)
    own = _pos(position_id="p2", ownership=Ownership.SESSION_OWNED)
    n = AccountPositionMode.NETTING
    assert not netting_entry_permitted(n, "1", Direction.LONG, [manual]).allowed  # same direction merge
    assert not netting_entry_permitted(n, "1", Direction.SHORT, [own]).allowed  # would reverse
    assert netting_entry_permitted(n, "1", Direction.LONG, [own]).allowed
    assert netting_entry_permitted(AccountPositionMode.HEDGING, "1", Direction.SHORT, [manual]).allowed
    assert not netting_entry_permitted(AccountPositionMode.UNKNOWN, "1", Direction.LONG, []).allowed


def _snap(orders: tuple[OrderHistoryInfo, ...], complete: bool = True,
          window_start: datetime | None = NOW - timedelta(minutes=5)) -> ReconciliationSnapshot:
    return ReconciliationSnapshot(account_id="a", taken_at=NOW + timedelta(minutes=1), positions=(),
                                  pending_orders=(), deals_since=(), deals_window_start=window_start,
                                  orders_since=orders, orders_window_start=window_start, complete=complete)


def test_order_absence_proof() -> None:
    coid = make_client_order_id(new_session_id(), 3)
    assert order_absence_proven(_snap(()), coid, NOW)
    filled = OrderHistoryInfo(order_id="o", account_id="a", instrument_id="1", status=OrderHistoryStatus.FILLED,
                              updated_at=NOW, client_order_id=coid)
    assert not order_absence_proven(_snap((filled,)), coid, NOW)
    assert not order_absence_proven(_snap((), complete=False), coid, NOW)
    assert not order_absence_proven(_snap((), window_start=NOW + timedelta(seconds=1)), coid, NOW)


def test_instrument_level_capabilities_exist() -> None:
    req = CapabilityRequirement(market=MarketType.FOREX, directions=frozenset({Direction.SHORT}))
    assert req.amend_protection and not req.accepts_guaranteed_stop


# -- config ------------------------------------------------------------------------------------------


def test_with_changes_revalidates_and_diffs(forex_demo_config: SessionConfig) -> None:
    new, diff = forex_demo_config.with_changes(trading_style=TradingStyle.INTRADAY)
    assert [c.path for c in diff] == ["trading_style"] and not diff[0].risk_related
    assert new.risk == forex_demo_config.risk
    with pytest.raises(ValidationError):
        forex_demo_config.model_copy(update={"allow_overnight_positions": True})
    _, diff = forex_demo_config.with_changes(maximum_session_loss=Decimal("5"))
    assert diff[0].risk_related


def test_crypto_model_copy_cannot_bypass(crypto_paper_config: SessionConfig) -> None:
    with pytest.raises(ValidationError):
        crypto_paper_config.model_copy(update={"maximum_effective_leverage": Decimal("5")})


@pytest.mark.parametrize(
    "window",
    [("15:30", "03:00", "16:45"), ("03:00", "16:30", "16:45"), ("03:00", "17:00", "16:45")],
)
def test_schedule_window_validation(window: tuple[str, str, str]) -> None:
    start, end, flatten = window
    with pytest.raises(ValidationError):
        ScheduleSettings(market_timezone="America/New_York", entry_window_start=start,
                         entry_window_end=end, daily_flatten_time=flatten)


def test_paper_execution_and_account_environments(forex_demo_config: SessionConfig) -> None:
    paper, _ = forex_demo_config.with_changes(mode=Mode.PAPER)
    assert paper.execution_provider() is Provider.SIMULATED
    assert forex_demo_config.execution_provider() is Provider.CTRADER
    assert account_environment_permitted(Mode.PAPER, BrokerEnvironment.DEMO)
    assert account_environment_permitted(Mode.PAPER, BrokerEnvironment.SIMULATED)
    assert not account_environment_permitted(Mode.PAPER, BrokerEnvironment.LIVE)
    assert not account_environment_permitted(Mode.BROKER_DEMO, BrokerEnvironment.SIMULATED)
    assert not account_environment_permitted(Mode.LIVE, BrokerEnvironment.LIVE)


# -- accounting: remaining allowance subtracts open stop risk --------------------------------------


class _FixedLedger(SessionLedger):
    def __init__(self, target: FrozenTarget, snap: SessionEquitySnapshot) -> None:
        self._t, self._s = target, snap

    @property
    def target(self) -> FrozenTarget:
        return self._t

    def record_deal(self, deal: DealInfo) -> None: ...
    def register_planned_risk(self, position_id: str, planned_loss_at_stop: Money) -> None: ...
    def record_cost(self, cost: CostEntry) -> None: ...
    def mark_to_market(self, valuations: Sequence[PositionValuation], as_of: datetime) -> None: ...
    def snapshot(self, as_of: datetime) -> SessionEquitySnapshot:
        return self._s
    def realised_trades(self) -> Sequence[RealisedTrade]:
        return ()
    def record_amendment(self, amendment: object) -> bool:  # type: ignore[override]
        return False
    def entries(self) -> Sequence[object]:  # type: ignore[override]
        return ()


def test_remaining_loss_allowance_subtracts_open_stop_risk() -> None:
    usd = lambda v: Money.of(v, "USD")  # noqa: E731
    target = FrozenTarget(session_id="s", currency="USD", allocation=usd("10"), target_net_profit=usd("100"),
                          required_ending_equity=usd("110"), maximum_session_loss=usd("10"), frozen_at=NOW)
    z = usd("0")
    snap = SessionEquitySnapshot(session_id="s", currency="USD", as_of=NOW, allocation=usd("10"),
                                 realised_pnl=z, unrealized_pnl=z, unattributed_costs=z, fees_total=z,
                                 financing_total=z, margin_used=z, notional_exposure=z,
                                 estimated_exit_costs=z, planned_stop_risk=usd("7"), open_positions=1,
                                 closed_trades=0, wins=0, losses=0, all_realised_confirmed=True)
    ledger = _FixedLedger(target, snap)
    assert ledger.remaining_loss_allowance(NOW, pending_reservations=z) == usd("3")
    # outstanding (pending-order) reservations also consume the allowance
    assert ledger.remaining_loss_allowance(NOW, pending_reservations=usd("2")) == usd("1")
    assert ledger.remaining_loss_allowance(NOW, pending_reservations=usd("5")) == z


# -- services / dto ------------------------------------------------------------------------------------


def test_history_result_refuses_mixed_modes() -> None:
    q = HistoryQuery(mode=Mode.PAPER)
    with pytest.raises(ValidationError):
        HistoryResult(query=q, rows=(), totals=(HistoryTotals(mode=Mode.BROKER_DEMO, currency="USD", trades=0,
                                                              wins=0, losses=0, net_pnl=Money.of("0", "USD"),
                                                              fees=Money.of("0", "USD")),))
    with pytest.raises(ValidationError):
        HistoryQuery()  # type: ignore[call-arg]  # mode is mandatory


def test_protocols_are_importable() -> None:
    for proto in (SessionStore, TradeStore, AdapterRegistry, ConnectionService, SessionService):
        assert hasattr(proto, "__protocol_attrs__") or proto is not None
    assert issubclass(BrokerAccountSession, object) and issubclass(BrokerAdapter, object)
    assert time(0, 0) < time(1, 0)
