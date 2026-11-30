"""Smoke tests for contract revision 3.1 (architecture-review fixes). Owned
by the architect; work packages add behavioural tests in their own dirs."""

from __future__ import annotations

import inspect
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.accounting.base import (
    FINANCING_SOURCE_PREFIX,
    PositionValuation,
    evaluate_target,
    financing_cost_delta,
    target_blocks_entries,
    target_latch_required,
)
from backend.brokers.base import CapabilityRequirement, ExecutionEvent, OrderRequest
from backend.config.schema import (
    FilterSettings,
    RiskSettings,
    ScheduleSettings,
    SessionConfig,
    classify_running_change,
    parse_strategy_version,
)
from backend.core.enums import (
    BrokerEnvironment,
    CostKind,
    Direction,
    ExecutionEventKind,
    MarketType,
    Mode,
    OrderIntent,
    OrderType,
    Provider,
    SessionState,
    TargetStatus,
    TradingStyle,
)
from backend.core.errors import BrokerEnvironmentError, LiveTradingDisabledError
from backend.core.ids import make_client_order_id, new_session_id
from backend.core.money import Money
from backend.core.state import SessionControls
from backend.data.base import Bar, PriceSide, assert_not_after
from backend.execution.base import (
    CommandKind,
    CommandPriority,
    IntentStatus,
    OrderIntentRecord,
    check_dispatch_route,
    execution_event_key,
)
from backend.persistence.ports import (
    CommandState,
    ControlCommandRecord,
    SessionRecord,
    WorkerCommandKind,
    simulated_execution_account_id,
)
from backend.services.contracts import SessionService
from backend.sessions.base import GATE_CODE_REASONS
from backend.strategies.base import NO_MODEL_VERSION, ResearchSpec, session_strategy_key
from backend.validation.base import ValidationStatus, model_valid, validation_problems
from test_contracts_v3_smoke import NOW, TARGET, USD, _SPEC_KW, _key, _record, _snap, _spec  # type: ignore[import-not-found]

ROOT = Path(__file__).resolve().parents[1]


# -- execution ---------------------------------------------------------------------------------------


def test_repeatable_order_events_get_distinct_keys() -> None:
    a = ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCEL_REJECTED, account_id="a", occurred_at=NOW, order_id="o1")
    b = ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCEL_REJECTED, account_id="a",
                       occurred_at=NOW + timedelta(minutes=2), order_id="o1")
    assert execution_event_key(a) != execution_event_key(b)
    c1 = ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCELLED, account_id="a", occurred_at=NOW, order_id="o1")
    c2 = ExecutionEvent(kind=ExecutionEventKind.ORDER_CANCELLED, account_id="a",
                        occurred_at=NOW + timedelta(seconds=1), order_id="o1")
    assert execution_event_key(c1) == execution_event_key(c2)  # terminal status: duplicate delivery


def _open_intent(env: BrokerEnvironment) -> OrderIntentRecord:
    sid = new_session_id()
    req = OrderRequest(client_order_id=make_client_order_id(sid, 1), session_id=sid, account_id="a",
                       instrument_id="1", canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
                       direction=Direction.LONG, order_type=OrderType.MARKET, quantity=Decimal("1000"),
                       created_at=NOW)
    return OrderIntentRecord(intent_id="i", command_id="c", session_id=sid, provider=Provider.SIMULATED,
                             environment=env, account_id="a", kind=CommandKind.OPEN_POSITION,
                             priority=CommandPriority.ENTRY, status=IntentStatus.PERSISTED, created_at=NOW,
                             client_order_id=req.client_order_id, open_request=req, reservation_id="r",
                             decision_at=NOW, decision_reference_price=Decimal("1.1"))


def test_dispatch_route_uses_the_actual_handle() -> None:
    sim = _open_intent(BrokerEnvironment.SIMULATED)
    check_dispatch_route(Mode.RESEARCH_SIMULATION, sim, BrokerEnvironment.SIMULATED)
    with pytest.raises(BrokerEnvironmentError):  # research intent wired to a DEMO handle
        check_dispatch_route(Mode.RESEARCH_SIMULATION, sim, BrokerEnvironment.DEMO)
    demo = _open_intent(BrokerEnvironment.DEMO)
    with pytest.raises(BrokerEnvironmentError):  # handle differs from the intent's environment
        check_dispatch_route(Mode.BROKER_DEMO, demo, BrokerEnvironment.SIMULATED)
    with pytest.raises((LiveTradingDisabledError, BrokerEnvironmentError)):
        check_dispatch_route(Mode.BROKER_DEMO, demo, BrokerEnvironment.LIVE)


# -- accounting ---------------------------------------------------------------------------------------


def test_target_latch_and_unvalued_residuals() -> None:
    reached = evaluate_target(_snap(1, "0", "100"), TARGET, False)
    flat_above = evaluate_target(_snap(0, "100", "0"), TARGET, False)  # broker TP took it flat above target
    assert target_latch_required(reached) and target_latch_required(flat_above)
    unvalued = evaluate_target(_snap(0, "100", "0", unvalued_residuals=1), TARGET, True)
    assert unvalued.status is TargetStatus.UNRESOLVED and target_blocks_entries(unvalued)
    assert not target_latch_required(evaluate_target(_snap(1, "0", "1"), TARGET, False))


def test_financing_delta_rule_is_idempotent() -> None:
    first = financing_cost_delta(position_id="p1", reported_cumulative=USD("0.30"), booked_total=USD("0"), as_of=NOW)
    assert first is not None and first.kind is CostKind.FINANCING and first.amount == USD("0.30")
    assert first.source_id.startswith(FINANCING_SOURCE_PREFIX)
    assert financing_cost_delta(position_id="p1", reported_cumulative=USD("0.30"), booked_total=USD("0.30"),
                                as_of=NOW + timedelta(hours=1)) is None  # replay / duplicate
    credit = financing_cost_delta(position_id="p1", reported_cumulative=USD("0.10"), booked_total=USD("0.30"),
                                  as_of=NOW + timedelta(days=1))
    assert credit is not None and credit.amount == USD("-0.20")


def test_position_valuation_stale_needs_reason() -> None:
    kw: dict[str, object] = dict(position_id="p", canonical_symbol="EURUSD", direction=Direction.LONG,
                                 quantity=Decimal("1000"), entry_price=Decimal("1.1"),
                                 executable_close_price=Decimal("1.1"), unrealized_pnl=USD("0"),
                                 notional_exposure=USD("1100"), conversion_ref=(), as_of=NOW)
    PositionValuation(**kw, stale=True, stale_reason="QUOTE_STALE:EURUSD")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PositionValuation(**kw, stale=True)  # type: ignore[arg-type]


# -- validation / strategy identity -----------------------------------------------------------------


def test_model_valid_checks_broker_spec_and_label() -> None:
    args = dict(key=_key(), instrument="EURUSD", direction=Direction.LONG, now=NOW, spec=_spec())
    assert model_valid(_record(), broker_name="demo", **args) == (True, "OK")
    assert model_valid(_record(), broker_name="other-broker", **args)[1] == "SCOPE_BROKER_MISMATCH"
    assert model_valid(_record(research_spec_hash="stale"), broker_name="demo", **args)[1] == "SPEC_HASH_MISMATCH"
    assert model_valid(_record(label_definition="any TP"), broker_name="demo", **args)[1] == "LABEL_MISMATCH"
    assert "APPROVAL_INCOMPLETE" in validation_problems(_record(approved_by=None), NOW)
    assert "APPROVAL_INCOMPLETE" not in validation_problems(
        _record(approved_by=None, approved_at=None, status=ValidationStatus.CANDIDATE), NOW)
    with pytest.raises(ValueError):
        _record(observed_net_positive_rate=Decimal("1.2"))


def test_content_hash_covers_capability_requirements() -> None:
    req = CapabilityRequirement(market=MarketType.FOREX, directions=frozenset({Direction.LONG}))
    with_req = ResearchSpec(**(_SPEC_KW | {"capability_requirements": req}))  # type: ignore[arg-type]
    gsl = CapabilityRequirement(market=MarketType.FOREX, directions=frozenset({Direction.LONG}),
                                accepts_guaranteed_stop=True)
    with_gsl = ResearchSpec(**(_SPEC_KW | {"capability_requirements": gsl}))  # type: ignore[arg-type]
    assert len({_spec().content_hash(), with_req.content_hash(), with_gsl.content_hash()}) == 3
    assert _spec().strategy_version == "eurusd-baseline@1"


def test_session_strategy_key_and_version_format(forex_demo_config: SessionConfig) -> None:
    key = session_strategy_key(forex_demo_config)
    assert key.provider is Provider.CTRADER and key.model_version == NO_MODEL_VERSION
    assert key.strategy_version == "eurusd-baseline@1"
    assert parse_strategy_version("eurusd-baseline@1") == ("eurusd-baseline", "1")
    with pytest.raises(ValidationError):
        forex_demo_config.with_changes(strategy_version="eurusd-baseline")


# -- config ---------------------------------------------------------------------------------------------


def test_schedule_required_and_crypto_overnight(crypto_paper_config: SessionConfig) -> None:
    assert crypto_paper_config.schedule_required() and crypto_paper_config.daily_flatten_enforced()
    overnight, _ = crypto_paper_config.with_changes(allow_overnight_positions=True)
    assert not overnight.schedule_required() and not overnight.daily_flatten_enforced()


def test_margin_protection_ratio_and_risk_diff(forex_demo_config: SessionConfig) -> None:
    assert RiskSettings(max_risk_per_trade=Decimal("1"), slippage_allowance_bps=Decimal("1")) \
        .margin_protection_free_margin_ratio == Decimal("0.25")
    with pytest.raises(ValidationError):
        RiskSettings(max_risk_per_trade=Decimal("1"), slippage_allowance_bps=Decimal("1"),
                     margin_protection_free_margin_ratio=Decimal("0.6"))
    _, diff = forex_demo_config.with_changes(filters=FilterSettings(max_spread_pips=Decimal("3")),
                                             model_version="m2")
    by_path = {c.path: c for c in diff}
    assert by_path["filters.max_spread_pips"].risk_related
    assert by_path["model_version"].identity_related
    tighter, _ = forex_demo_config.with_changes(filters=FilterSettings(max_spread_pips=Decimal("1.0")))
    assert classify_running_change(forex_demo_config, tighter).allowed


# -- persistence / services / sessions ----------------------------------------------------------------


def test_started_record_freezes_spec_and_execution_account(forex_demo_config: SessionConfig) -> None:
    started = SessionControls(started=True)
    with pytest.raises(ValueError):
        SessionRecord(session_id="s", config=forex_demo_config, state=SessionState.RUNNING, version=1,
                      created_at=NOW, controls=started, started_at=NOW, config_hash="h")
    SessionRecord(session_id="s", config=forex_demo_config, state=SessionState.RUNNING, version=1, created_at=NOW,
                  controls=started, started_at=NOW, config_hash="h", research_spec_hash="sh",
                  execution_account_id="acct-1")
    assert simulated_execution_account_id("abc") == "sim-abc"
    cmd = ControlCommandRecord(command_id="c1", kind=WorkerCommandKind.STOP_AND_FLATTEN, session_id="s",
                               actor="local", payload_json="{}", created_at=NOW)
    assert cmd.state is CommandState.PENDING


def test_user_stop_cannot_choose_a_latch_reason() -> None:
    params = inspect.signature(SessionService.stop).parameters
    assert set(params) == {"self", "session_id", "actor"}


_BLOCK_CODE = re.compile(r'GateDecision\.block\(\s*[^,()]+,\s*"([A-Z_]+)"', re.S)
_EXTRA_EMITTED = {"SESSION_LOSS_ALLOWANCE", "CONCURRENCY_LIMIT", "NOTIONAL_EXPOSURE_CAP", "VALUATION_STALE",
                  "COSTS_EXCEED_EDGE", "NEGATIVE_EXPECTED_VALUE", "INSUFFICIENT_EVIDENCE", "EVIDENCE_EXPIRED",
                  "MODEL_SCOPE_MISMATCH", "SCOPE_BROKER_MISMATCH", "SPEC_HASH_MISMATCH", "LABEL_MISMATCH",
                  "QUOTE_OUTLIER", "QUOTE_GAP", "QUOTE_INVALID", "HISTORY_NOT_WARM", "ENTRY_QUEUE_EXPIRED"}


def test_every_emitted_gate_code_is_mapped() -> None:
    from backend.risk.base import SizingBlockerCode

    emitted = set(_EXTRA_EMITTED) | {c.value for c in SizingBlockerCode}
    for path in (ROOT / "backend").rglob("*.py"):
        emitted |= set(_BLOCK_CODE.findall(path.read_text(encoding="utf-8")))
    unmapped = sorted(c for c in emitted if c not in GATE_CODE_REASONS)
    assert not unmapped, f"gate codes without a NoTradeReason mapping: {unmapped}"


# -- market data --------------------------------------------------------------------------------------------


def test_bars_and_no_future_data() -> None:
    bar = Bar(canonical_symbol="EURUSD", resolution=timedelta(minutes=1), start=NOW - timedelta(minutes=1), end=NOW,
              side=PriceSide.BID, open=Decimal("1.1"), high=Decimal("1.2"), low=Decimal("1.0"), close=Decimal("1.15"))
    assert_not_after([bar.end], NOW)
    with pytest.raises(ValueError):
        assert_not_after([NOW + timedelta(seconds=1)], NOW)
    with pytest.raises(ValueError):
        Bar(canonical_symbol="EURUSD", resolution=timedelta(minutes=1), start=NOW, end=NOW + timedelta(minutes=1),
            side=PriceSide.MID, open=Decimal("1.1"), high=Decimal("1.0"), low=Decimal("1.0"), close=Decimal("1.1"))


def test_schedule_settings_still_validate() -> None:
    ScheduleSettings(market_timezone="UTC", entry_window_start="01:00", entry_window_end="20:00",
                     daily_flatten_time="23:00")
