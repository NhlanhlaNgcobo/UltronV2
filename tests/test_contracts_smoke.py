"""Smoke tests for the frozen core contracts. Owned by the architect; work
packages add their own tests under ``tests/<package>/``."""

from __future__ import annotations

import importlib
import pkgutil
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

import backend
from backend.accounting.base import FrozenTarget, SessionEquitySnapshot, evaluate_target
from backend.brokers.base import OrderRequest, Quote
from backend.brokers.ig import IgAdapter
from backend.brokers.oanda import OandaAdapter
from backend.calendars.base import CalendarAvailability, UnavailableEventCalendar
from backend.config.schema import PreflightResult, PreflightReview, SessionConfig
from backend.core.enums import (
    Direction,
    Mode,
    OrderIntent,
    OrderSide,
    OrderType,
    SessionState,
    TargetStatus,
)
from backend.core.errors import (
    BrokerUnavailableError,
    CurrencyMismatchError,
    FloatNotAllowedError,
    InvalidStateTransitionError,
    LiveTradingDisabledError,
)
from backend.core.gates import combine_gates
from backend.core.ids import make_client_order_id, new_session_id, parse_client_order_id
from backend.core.money import Money, decimal_from_wire_double, quantize_down_to_step, to_decimal
from backend.core.safety import LIVE_TRADING_ENABLED, assert_mode_permitted
from backend.core.state import SessionControls, assert_transition, entries_permitted, manages_positions
from backend.security.secrets import Secret, SecretBox
from backend.strategies.base import StrategyKey
from backend.validation.base import NoValidatedModels

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def test_all_backend_modules_import() -> None:
    for mod in pkgutil.walk_packages(backend.__path__, prefix="backend."):
        importlib.import_module(mod.name)


# money ---------------------------------------------------------------------


def test_floats_rejected_everywhere() -> None:
    with pytest.raises(FloatNotAllowedError):
        to_decimal(0.1)  # type: ignore[arg-type]
    with pytest.raises(FloatNotAllowedError):
        Money(0.1, "USD")  # type: ignore[arg-type]


def test_money_currency_safety() -> None:
    assert Money.of("10.00", "USD") + Money.of("100.00", "USD") == Money.of("110.00", "USD")
    with pytest.raises(CurrencyMismatchError):
        Money.of("1", "USD") + Money.of("1", "ZAR")


def test_wire_double_and_step_rounding() -> None:
    assert decimal_from_wire_double(1.08123, 5) == Decimal("1.08123")
    assert quantize_down_to_step(Decimal("1234.9"), Decimal("1000")) == Decimal("1000")


# config ---------------------------------------------------------------------


def test_forex_config_target_and_leverage(forex_demo_config: SessionConfig) -> None:
    assert forex_demo_config.required_ending_equity() == Money.of("110.00", "USD")
    # null leverage means unleveraged, never unlimited
    assert forex_demo_config.maximum_effective_leverage is None
    assert forex_demo_config.effective_leverage_cap() == Decimal("1")


def test_config_rejects_float_money(forex_demo_config: SessionConfig) -> None:
    data = forex_demo_config.model_dump()
    data["initial_budget"] = 10.0
    with pytest.raises(ValidationError):
        SessionConfig.model_validate(data)


def test_config_json_roundtrip(forex_demo_config: SessionConfig) -> None:
    again = SessionConfig.model_validate_json(forex_demo_config.model_dump_json())
    assert again == forex_demo_config


@pytest.mark.parametrize(
    "change",
    [
        {"allowed_directions": ("LONG", "SHORT")},  # crypto spot is long-only
        {"maximum_effective_leverage": "2"},  # crypto spot is unleveraged
        {"minimum_validated_probability": "0.80"},  # gate may not be lowered
        {"maximum_session_loss": "50"},  # cannot exceed allocation
        {"provider": "CTRADER"},  # cTrader does not serve crypto spot
    ],
)
def test_crypto_invariants(crypto_paper_config: SessionConfig, change: dict) -> None:
    data = crypto_paper_config.model_dump(mode="json") | change
    with pytest.raises(ValidationError):
        SessionConfig.model_validate(data)


def test_forex_overnight_rejected(forex_demo_config: SessionConfig) -> None:
    data = forex_demo_config.model_dump(mode="json") | {"allow_overnight_positions": True}
    with pytest.raises(ValidationError):
        SessionConfig.model_validate(data)


def test_preflight_result_types() -> None:
    review = PreflightReview(
        account_currency="USD",
        session_allocation=Money.of("10", "USD"),
        target_net_profit=Money.of("100", "USD"),
        target_ending_equity=Money.of("110", "USD"),
        maximum_session_loss=None,
        effective_leverage_cap=Decimal("1"),
    )
    result = PreflightResult(evaluated_at=NOW, review=review)
    assert result.passed
    assert '"amount":"110"' in result.model_dump_json()


# safety & state ----------------------------------------------------------------


def test_live_is_hard_disabled() -> None:
    assert LIVE_TRADING_ENABLED is False
    with pytest.raises(LiveTradingDisabledError):
        assert_mode_permitted(Mode.LIVE)
    assert_mode_permitted(Mode.BROKER_DEMO)


def test_state_machine() -> None:
    running = SessionControls(started=True)
    assert entries_permitted(SessionState.RUNNING, controls=running)
    assert not entries_permitted(SessionState.RECONCILING, controls=running)
    assert not entries_permitted(SessionState.EXIT_PENDING, controls=running)
    assert manages_positions(SessionState.EXIT_PENDING)
    assert_transition(SessionState.RUNNING, SessionState.EXIT_PENDING, controls=running)
    with pytest.raises(InvalidStateTransitionError):
        assert_transition(SessionState.COMPLETED, SessionState.RUNNING, controls=running)
    with pytest.raises(InvalidStateTransitionError):
        assert_transition(SessionState.EXIT_PENDING, SessionState.READY, controls=running)


def test_gates_fail_closed() -> None:
    allowed, blocking = combine_gates([])
    assert not allowed and blocking


# brokers -----------------------------------------------------------------------


@pytest.mark.parametrize("adapter_cls", [OandaAdapter, IgAdapter])
async def test_interface_only_adapters_never_fake(adapter_cls: type) -> None:
    adapter = adapter_cls()
    assert adapter.availability().available is False
    with pytest.raises(BrokerUnavailableError):
        await adapter.connect()
    with pytest.raises(BrokerUnavailableError):
        await adapter.discover_accounts()


def test_close_requires_position_id() -> None:
    sid = new_session_id()
    common = dict(
        client_order_id=make_client_order_id(sid, 1),
        session_id=sid,
        account_id="a",
        instrument_id="1",
        canonical_symbol="EURUSD",
        direction=Direction.SHORT,
        order_type=OrderType.MARKET,
        quantity=Decimal("1000"),
        created_at=NOW,
    )
    with pytest.raises(ValueError):
        OrderRequest(intent=OrderIntent.CLOSE, **common)
    req = OrderRequest(intent=OrderIntent.CLOSE, position_id="p1", **common)
    assert req.side is OrderSide.BUY  # closing a short buys
    assert parse_client_order_id(req.client_order_id) == (sid[:12], 1)


def test_quote_close_sides() -> None:
    q = Quote(instrument_id="1", bid=Decimal("1.1000"), ask=Decimal("1.1002"), time=NOW, received_at=NOW)
    assert q.exit_price(Direction.LONG) == Decimal("1.1000")
    assert q.exit_price(Direction.SHORT) == Decimal("1.1002")


# accounting / calendars / models ---------------------------------------------------


def _snap(open_positions: int, realised: str, unreal: str) -> SessionEquitySnapshot:
    z = Money.zero("USD")
    return SessionEquitySnapshot(
        session_id="s", currency="USD", as_of=NOW, allocation=Money.of("10", "USD"),
        realised_pnl=Money.of(realised, "USD"), unrealized_pnl=Money.of(unreal, "USD"),
        unattributed_costs=z, fees_total=z, financing_total=z, margin_used=z,
        notional_exposure=z, estimated_exit_costs=z, planned_stop_risk=z, open_positions=open_positions,
        closed_trades=1, wins=1, losses=0, all_realised_confirmed=True,
    )


def test_target_estimate_vs_confirmed() -> None:
    target = FrozenTarget(
        session_id="s", currency="USD", allocation=Money.of("10", "USD"),
        target_net_profit=Money.of("100", "USD"), required_ending_equity=Money.of("110", "USD"),
        maximum_session_loss=Money.of("10", "USD"), frozen_at=NOW,
    )
    assert evaluate_target(_snap(1, "0", "100"), target, False).status is TargetStatus.REACHED_ESTIMATED
    assert evaluate_target(_snap(0, "99.99", "0"), target, True).status is TargetStatus.TRIGGERED_BUT_NOT_ACHIEVED
    assert evaluate_target(_snap(0, "100", "0"), target, True).status is TargetStatus.ACHIEVED


def test_fail_closed_stubs() -> None:
    assert UnavailableEventCalendar().status(NOW).availability is CalendarAvailability.UNAVAILABLE
    key = StrategyKey(
        market_type="FOREX", trading_style="SCALPING", provider="CTRADER",  # type: ignore[arg-type]
        strategy_version="x@1", model_version="y",
    )
    assert tuple(NoValidatedModels().records_for(key)) == ()


# persistence / security ---------------------------------------------------------------


def test_decimal_text_roundtrip() -> None:
    from sqlalchemy import Column, Integer, MetaData, Table, insert, select

    from backend.persistence.db import make_engine
    from backend.persistence.types import DecimalText, UtcDateTime

    md = MetaData()
    t = Table("t", md, Column("id", Integer, primary_key=True), Column("v", DecimalText()), Column("ts", UtcDateTime()))
    eng = make_engine("sqlite+pysqlite:///:memory:")
    md.create_all(eng)
    with eng.begin() as c:
        c.execute(insert(t).values(v=Decimal("0.1000000000000000000001"), ts=NOW))
        row = c.execute(select(t.c.v, t.c.ts)).one()
    assert row.v == Decimal("0.1000000000000000000001")
    assert row.ts == NOW


def test_secret_box_roundtrip() -> None:
    from cryptography.fernet import Fernet

    box = SecretBox(Fernet.generate_key())
    s = Secret("refresh-token-value")
    assert "refresh" not in repr(s)
    assert box.decrypt(box.encrypt(s)) == s


def test_tests_cannot_reach_network() -> None:
    import socket

    with pytest.raises(RuntimeError):
        socket.create_connection(("203.0.113.1", 5035), timeout=1)  # TEST-NET-3, no DNS
