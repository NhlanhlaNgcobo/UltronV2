"""Smoke tests for contract revision 3 (v1.3 amendments). Owned by the
architect; work packages add behavioural tests in their own directories."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from backend.accounting.base import (
    AmendmentKind,
    FrozenTarget,
    LedgerAmendment,
    SessionEquitySnapshot,
    SessionReport,
    amend_report,
    classify_outcome,
    evaluate_target,
)
from backend.brokers.base import DealInfo, ExecutionEvent, OrderRequest
from backend.brokers.paper.policy import FillPolicy
from backend.config.schema import (
    ChangeDirection,
    ReadinessFlags,
    SessionConfig,
    classify_running_change,
    config_hash,
)
from backend.core.enums import (
    BrokerEnvironment,
    DealStatus,
    DecisionOutcome,
    Direction,
    ExecutionEventKind,
    MarketType,
    Mode,
    NoTradeReason,
    OrderIntent,
    OrderSide,
    OrderType,
    Provider,
    SessionEndReason,
    SessionOutcome,
    SessionState,
    TargetStatus,
    TradingStyle,
)
from backend.core.errors import BrokerEnvironmentError, InvalidStateTransitionError, LeaseLostError, LiveTradingDisabledError
from backend.core.freshness import ClockHealth, DataFreshnessPolicy, clock_gate, quote_freshness_gate
from backend.core.ids import make_client_order_id, new_session_id
from backend.core.lease import LeaseGrant, check_grant, execution_lease_scope
from backend.core.money import Money
from backend.core.safety import assert_execution_route
from backend.core.state import (
    ALLOWED_TRANSITIONS,
    ObservedExposure,
    ResidualHolding,
    SessionControls,
    assert_transition,
    can_transition,
    completion_blockers,
    entries_permitted,
)
from backend.execution.base import (
    CommandKind,
    CommandPriority,
    IntentStatus,
    OrderIntentRecord,
    RetryPolicy,
    execution_event_key,
    intent_transition_allowed,
)
from backend.persistence.ports import SessionRecord
from backend.services.dto import PerformanceStats
from backend.sessions.base import (
    READINESS_CATEGORIES,
    DecisionRecord,
    ReadinessItem,
    ReadinessPanel,
    ReadinessStatus,
    gate_code_to_reason,
)
from backend.strategies.base import EntrySignal, ProbabilitySource, ResearchSpec, StrategyKey, TimeoutTreatment
from backend.validation.base import (
    CalibrationEvidence,
    DataSplits,
    DatasetIdentity,
    EffectiveSamplePolicy,
    LowerBoundMethod,
    LowerBoundPolicy,
    ModelValidationRecord,
    Period,
    StressCase,
    ValidationScope,
    ValidationStatus,
    NetExpectedValue,
    evidence_gate,
    validation_problems,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
S = SessionState
USD = lambda v: Money.of(v, "USD")  # noqa: E731
STARTED = SessionControls(started=True)


def _observed(**kw: object) -> ObservedExposure:
    base: dict[str, object] = dict(
        as_of=NOW, snapshot_complete=True, owned_open_positions=0, executable_entry_orders=0,
        unresolved_order_outcomes=0, unknown_ownership_records=0,
    )
    base.update(kw)
    return ObservedExposure(**base)  # type: ignore[arg-type]


# -- state machine (v1.3 section 6) ---------------------------------------------------------------


def test_happy_lifecycle_and_controls() -> None:
    pre = SessionControls()
    assert_transition(S.DRAFT, S.PREFLIGHT, controls=pre)
    assert_transition(S.PREFLIGHT, S.READY, controls=pre)
    assert_transition(S.READY, S.RECONCILING, controls=STARTED)  # Start -> startup reconcile
    assert_transition(S.RECONCILING, S.RUNNING, controls=STARTED)
    assert entries_permitted(S.RUNNING, controls=STARTED)
    paused = SessionControls(started=True, entries_paused=True)
    assert_transition(S.RUNNING, S.PAUSED_ENTRIES, controls=paused)
    assert not entries_permitted(S.RUNNING, controls=paused)
    assert not can_transition(S.PAUSED_ENTRIES, S.RUNNING, controls=paused)
    assert_transition(S.PAUSED_ENTRIES, S.RUNNING, controls=STARTED)
    latched = STARTED.latch(SessionEndReason.TARGET_TRIGGERED, NOW)
    assert_transition(S.RUNNING, S.STOPPING, controls=latched)
    assert_transition(S.STOPPING, S.RECONCILING, controls=latched)
    with pytest.raises(InvalidStateTransitionError):
        assert_transition(S.RECONCILING, S.COMPLETED, controls=latched, observed=_observed(owned_open_positions=1))
    assert_transition(S.RECONCILING, S.COMPLETED, controls=latched, observed=_observed())


def test_latch_never_allows_new_exposure_from_any_state() -> None:
    latched = STARTED.latch(SessionEndReason.USER_STOPPED, NOW)
    for src in ALLOWED_TRANSITIONS:
        for new in (S.RUNNING, S.PAUSED_ENTRIES, S.BLOCKED, S.READY, S.DRAFT):
            assert not can_transition(src, new, controls=latched)


def test_completion_requires_verification() -> None:
    latched = STARTED.latch(SessionEndReason.DEADLINE_REACHED, NOW)
    for src in (S.STOPPING, S.EXIT_PENDING):  # must pass through RECONCILING
        assert not can_transition(src, S.COMPLETED, controls=latched, observed=_observed())
    assert completion_blockers(None) == ("NOT_RECONCILED",)
    assert "UNRESOLVED_ORDER_OUTCOMES" in completion_blockers(_observed(unresolved_order_outcomes=1))
    assert "ENTRY_ORDERS_WORKING" in completion_blockers(_observed(executable_entry_orders=1))
    stale = _observed(owned_open_positions=2).mark_stale("disconnected")
    assert stale.owned_open_positions == 2 and stale.stale  # fault never implies flat
    dust = _observed(residual_holdings=(ResidualHolding(asset="BTC", quantity=Decimal("0.000003"),
                                                       estimated_value=Money.of("0.2", "USDT"), reason="minQty"),))
    assert completion_blockers(dust) == () and not dust.fully_flat


def test_controls_latch_semantics() -> None:
    first = STARTED.latch(SessionEndReason.TARGET_TRIGGERED, NOW)
    again = first.latch(SessionEndReason.EMERGENCY_STOP, NOW + timedelta(seconds=1))
    assert again.stop_requested is SessionEndReason.TARGET_TRIGGERED and again.emergency
    assert again.can_follow(first) and not STARTED.can_follow(first)
    assert SessionControls().latch(SessionEndReason.PROTECTION_FAILURE, NOW).emergency
    with pytest.raises(ValueError):
        SessionControls(started=True, stop_requested=SessionEndReason.CANCELLED_BEFORE_START, stop_requested_at=NOW)
    cancel = SessionControls().latch(SessionEndReason.CANCELLED_BEFORE_START, NOW)
    assert can_transition(S.BLOCKED, S.COMPLETED, controls=cancel)
    assert not can_transition(S.BLOCKED, S.COMPLETED, controls=STARTED.latch(SessionEndReason.USER_STOPPED, NOW))


# -- config freeze / tightening, modes, safety ------------------------------------------------------


def test_running_change_tighten_vs_loosen(forex_demo_config: SessionConfig) -> None:
    tighter, _ = forex_demo_config.with_changes(maximum_session_loss="5.00", allowed_directions=("LONG",))
    ok = classify_running_change(forex_demo_config, tighter)
    assert ok.allowed and set(ok.directions) == {ChangeDirection.TIGHTENING}
    looser, _ = forex_demo_config.with_changes(maximum_effective_leverage="2")  # null = 1x -> 2x
    assert not classify_running_change(forex_demo_config, looser).allowed
    target, _ = forex_demo_config.with_changes(target_net_profit="50.00")
    res = classify_running_change(forex_demo_config, target)
    assert not res.allowed and ChangeDirection.FORBIDDEN in res.directions
    assert config_hash(forex_demo_config) == config_hash(SessionConfig.model_validate_json(forex_demo_config.model_dump_json()))
    assert config_hash(forex_demo_config) != config_hash(tighter)


def test_research_simulation_mode_and_po_decisions(forex_demo_config: SessionConfig, crypto_paper_config: SessionConfig) -> None:
    research, _ = crypto_paper_config.with_changes(mode=Mode.RESEARCH_SIMULATION)
    assert research.execution_provider() is Provider.SIMULATED and research.is_research_simulation
    with pytest.raises(ValidationError):
        crypto_paper_config.with_changes(mode=Mode.BROKER_DEMO)  # SIMULATED provider outside simulator modes
    overnight, _ = crypto_paper_config.with_changes(allow_overnight_positions=True)  # crypto may opt in
    assert overnight.allow_overnight_positions and not crypto_paper_config.allow_overnight_positions
    with pytest.raises(ValidationError):
        forex_demo_config.with_changes(allow_overnight_positions=True)
    with pytest.raises(ValidationError):
        forex_demo_config.with_changes(maximum_session_loss="10.01")  # > allocation
    assert forex_demo_config.effective_leverage_cap() == Decimal("1")


def test_execution_route_is_enforced_server_side() -> None:
    assert_execution_route(Mode.BROKER_DEMO, BrokerEnvironment.DEMO)
    assert_execution_route(Mode.RESEARCH_SIMULATION, BrokerEnvironment.SIMULATED)
    with pytest.raises(LiveTradingDisabledError):
        assert_execution_route(Mode.BROKER_DEMO, BrokerEnvironment.LIVE)
    with pytest.raises(LiveTradingDisabledError):
        assert_execution_route(Mode.LIVE, BrokerEnvironment.LIVE)
    for mode in (Mode.PAPER, Mode.RESEARCH_SIMULATION):
        with pytest.raises(BrokerEnvironmentError):
            assert_execution_route(mode, BrokerEnvironment.DEMO)


def test_readiness_flags_are_separate() -> None:
    flags = ReadinessFlags(operational_ready=True, model_valid=False)
    assert flags.operational_ready and not flags.model_valid and not flags.live_permitted
    with pytest.raises(ValidationError):
        ReadinessFlags(operational_ready=True, model_valid=True, live_permitted=True)


# -- data freshness / clock / lease -----------------------------------------------------------------


def test_quote_freshness_and_clock() -> None:
    pol = DataFreshnessPolicy(max_quote_age_ms=1000, max_quote_event_age_ms=2000)
    ok = quote_freshness_gate(event_time=NOW, received_at=NOW, now=NOW + timedelta(milliseconds=500), policy=pol)
    assert ok.allowed
    stale = quote_freshness_gate(event_time=NOW, received_at=NOW, now=NOW + timedelta(seconds=2), policy=pol)
    assert stale.code == "STALE_QUOTE"
    future = quote_freshness_gate(event_time=NOW + timedelta(seconds=5), received_at=NOW, now=NOW, policy=pol)
    assert future.code == "FUTURE_TIMESTAMP"
    assert clock_gate(None).code == "CLOCK_UNKNOWN"
    assert clock_gate(ClockHealth.evaluate(5000, NOW, pol)).code == "CLOCK_UNHEALTHY"
    assert clock_gate(ClockHealth.evaluate(10, NOW, pol)).allowed
    strict = pol.stricter(DataFreshnessPolicy(max_quote_age_ms=200, max_quote_event_age_ms=9000))
    assert strict.max_quote_age_ms == 200 and strict.max_quote_event_age_ms == 2000


def test_fencing_token_check() -> None:
    scope = execution_lease_scope(Provider.CTRADER, BrokerEnvironment.DEMO, "acct-1")
    old = LeaseGrant(scope=scope, holder="w1", fencing_token=1, acquired_at=NOW, expires_at=NOW + timedelta(seconds=15))
    with pytest.raises(LeaseLostError):  # a takeover issued token 2: the old worker cannot dispatch
        check_grant(old, current_token=2, now=NOW + timedelta(seconds=1))
    with pytest.raises(LeaseLostError):
        check_grant(old, current_token=1, now=NOW + timedelta(seconds=15))
    check_grant(old, current_token=1, now=NOW + timedelta(seconds=1))


# -- execution contracts -------------------------------------------------------------------------------


def _open_request(sid: str) -> OrderRequest:
    return OrderRequest(client_order_id=make_client_order_id(sid, 1), session_id=sid, account_id="a",
                        instrument_id="1", canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
                        direction=Direction.LONG, order_type=OrderType.MARKET, quantity=Decimal("1000"),
                        created_at=NOW)


def test_outbox_intent_rules() -> None:
    sid = new_session_id()
    req = _open_request(sid)
    common = dict(intent_id="i1", command_id="c1", session_id=sid, provider=Provider.CTRADER,
                  environment=BrokerEnvironment.DEMO, account_id="a", kind=CommandKind.OPEN_POSITION,
                  status=IntentStatus.PERSISTED, created_at=NOW, client_order_id=req.client_order_id,
                  open_request=req, decision_at=NOW, decision_reference_price=Decimal("1.1"))
    with pytest.raises(ValueError):
        OrderIntentRecord(priority=CommandPriority.ENTRY, **common)  # no reservation
    with pytest.raises(ValueError):
        OrderIntentRecord(priority=CommandPriority.PROTECTIVE, reservation_id="r1", **common)
    OrderIntentRecord(priority=CommandPriority.ENTRY, reservation_id="r1", **common)
    assert intent_transition_allowed(IntentStatus.DISPATCHING, IntentStatus.UNKNOWN)
    assert not intent_transition_allowed(IntentStatus.FILLED, IntentStatus.ACKNOWLEDGED)  # forward only
    assert not intent_transition_allowed(IntentStatus.UNKNOWN, IntentStatus.PERSISTED)  # never resent
    assert intent_transition_allowed(IntentStatus.CANCEL_REQUESTED, IntentStatus.FILLED)  # cancel/fill race
    assert CommandPriority.EMERGENCY < CommandPriority.PROTECTIVE < CommandPriority.ENTRY < CommandPriority.RESEARCH


def test_event_key_dedupes_deals_and_retry_plateaus() -> None:
    deal = DealInfo(deal_id="d1", order_id="o1", position_id="p1", account_id="a", instrument_id="1",
                    canonical_symbol="EURUSD", direction=Direction.LONG, side=OrderSide.BUY, is_closing=False,
                    status=DealStatus.FILLED, quantity=Decimal("1000"), execution_price=Decimal("1.1"),
                    executed_at=NOW)
    e1 = ExecutionEvent(kind=ExecutionEventKind.ORDER_FILLED, account_id="a", occurred_at=NOW, deal=deal)
    e2 = ExecutionEvent(kind=ExecutionEventKind.ORDER_PARTIALLY_FILLED, account_id="a",
                        occurred_at=NOW + timedelta(seconds=3), deal=deal)
    assert execution_event_key(e1) == execution_event_key(e2) == "deal:d1"
    protective = RetryPolicy(initial_delay=timedelta(seconds=2), max_delay=timedelta(seconds=60))
    assert protective.delay(1) == timedelta(seconds=2) and protective.delay(10) == timedelta(seconds=60)
    assert not protective.exhausted(10_000)  # EXIT_PENDING is never abandoned


# -- evidence gate ---------------------------------------------------------------------------------------


def _key(market: MarketType = MarketType.FOREX) -> StrategyKey:
    return StrategyKey(market_type=market, trading_style=TradingStyle.INTRADAY,
                       provider=Provider.CTRADER if market is MarketType.FOREX else Provider.BINANCE,
                       strategy_version="eurusd-baseline@1", model_version="m1")


_SPEC_KW: dict[str, object] = dict(
    spec_id="eurusd-baseline", version="1", title="baseline", market_type=MarketType.FOREX,
    trading_style=TradingStyle.INTRADAY, instruments=("EURUSD",), directions=(Direction.LONG, Direction.SHORT),
    decision_frequency=timedelta(minutes=5), feature_lookbacks={"ret": timedelta(hours=1)},
    entry_predicate="close > 20-bar high", entry_order_type=OrderType.MARKET, stop_calculation="1.5 ATR",
    take_profit_calculation="1.0 ATR", max_hold=timedelta(hours=4),
    timeout_treatment=TimeoutTreatment.EXIT_AT_MARKET_COUNTS_AS_FAILURE, trading_schedule="London/NY",
    cost_model_id="demo", event_policy_id=None, invalidation_conditions=("spread > 2 pips",),
    success_event="TP before SL within max_hold", code_revision="abc", frozen_at=NOW,
    data_freshness=DataFreshnessPolicy(max_quote_age_ms=1000, max_quote_event_age_ms=2000),
)


def _spec() -> ResearchSpec:
    return ResearchSpec(**_SPEC_KW)  # type: ignore[arg-type]


def _record(**overrides: object) -> ModelValidationRecord:
    d = lambda days: NOW - timedelta(days=days)  # noqa: E731
    pol_at = d(40)
    base: dict[str, object] = dict(
        record_id="r1", key=_key(), research_spec_id="eurusd-baseline", research_spec_hash=_spec().content_hash(),
        scope=ValidationScope(market_type=MarketType.FOREX, trading_style=TradingStyle.INTRADAY,
                              provider=Provider.CTRADER, broker_name="demo", instruments=frozenset({"EURUSD"}),
                              directions=frozenset({Direction.LONG})),
        dataset=DatasetIdentity(dataset_id="ds", source="broker", licence="demo terms", first_timestamp=d(400),
                                last_timestamp=d(31), resolution="tick", bid_ask=True, candle_only=False,
                                feature_definitions=("ret_5m",), code_revision="abc"),
        splits=DataSplits(train=Period(start=d(400), end=d(200)), calibration=Period(start=d(195), end=d(100)),
                          test=Period(start=d(95), end=d(31)), embargo=timedelta(days=5),
                          label_horizon=timedelta(hours=4), max_feature_lookback=timedelta(days=1),
                          walk_forward_folds=5, test_evaluated_at=d(30)),
        label_definition="TP before SL within max_hold", cost_definition="demo costs",
        calibration=CalibrationEvidence(method="isotonic", reliability_plot_ref="plot.png",
                                        brier_score=Decimal("0.1"), log_loss=Decimal("0.3")),
        eligible_predictions=900, executed_trades=400, independent_time_blocks=120,
        effective_sample_size=Decimal("350"), traded_region_min_probability=Decimal("0.87"),
        observed_success_rate=Decimal("0.90"), success_lower_bound=Decimal("0.86"),
        lower_bound_policy=LowerBoundPolicy(confidence_level=Decimal("0.95"), method=LowerBoundMethod.BLOCK_BOOTSTRAP,
                                            block_length=timedelta(days=1), justification="daily blocks",
                                            declared_at=pol_at),
        effective_sample_policy=EffectiveSamplePolicy(min_effective_samples=300, min_independent_time_blocks=100,
                                                      block_definition="trading day", justification="j",
                                                      declared_at=pol_at),
        oos_net_expectancy_r=Decimal("0.05"), oos_avg_win_gross_r=Decimal("0.6"),
        oos_avg_loss_gross_r=Decimal("1.1"), observed_net_positive_rate=Decimal("0.88"), oos_max_drawdown_r=Decimal("6"), oos_profit_factor=Decimal("1.2"),
        oos_turnover=Decimal("3"), oos_exposure_fraction=Decimal("0.2"), fee_assumptions="f",
        spread_assumptions="s", slippage_assumptions="sl", rejected_orders=2, timeout_outcomes=10,
        stress_cases=(StressCase(name="2x spread", spread_multiplier=Decimal("2"), commission_multiplier=Decimal("1"),
                                 extra_latency_ms=200, extra_slippage_bps=Decimal("1"), pass_criteria="EV>0",
                                 criteria_declared_at=pol_at, net_expectancy=Decimal("0.01"), passed=True),),
        trials_recorded=12, trial_registry_ref="trials.csv", holdout_reused_for_selection=False,
        leakage_checks_passed=True, status=ValidationStatus.APPROVED, created_at=d(29), approved_at=d(28),
        approved_by="owner", expires_at=NOW + timedelta(days=60), review_rules=("monthly",),
    )
    base.update(overrides)
    return ModelValidationRecord(**base)  # type: ignore[arg-type]


def _signal(prob: str | None, key: StrategyKey | None = None) -> EntrySignal:
    return EntrySignal(key=key or _key(), research_spec_id="eurusd-baseline", research_spec_hash=_spec().content_hash(),
                       canonical_symbol="EURUSD", direction=Direction.LONG,
                       probability_source=ProbabilitySource.CALIBRATED_MODEL if prob else ProbabilitySource.NONE,
                       calibrated_probability=Decimal(prob) if prob else None, expected_net_value_r=Decimal("0.1"),
                       stop_loss=Decimal("1.09"), take_profit=Decimal("1.11"), max_holding_seconds=3600,
                       generated_at=NOW, inputs_as_of=NOW)


def test_validation_problems_detect_bad_evidence() -> None:
    assert validation_problems(_record(), NOW) == ()
    d = lambda days: NOW - timedelta(days=days)  # noqa: E731
    overlap = _record(splits=DataSplits(train=Period(start=d(400), end=d(150)), calibration=Period(start=d(195), end=d(100)),
                                        test=Period(start=d(95), end=d(31)), embargo=timedelta(days=5),
                                        label_horizon=timedelta(hours=4), max_feature_lookback=timedelta(days=1),
                                        walk_forward_folds=5, test_evaluated_at=d(30)))
    assert "SPLIT_OVERLAP" in validation_problems(overlap, NOW)
    assert "FEATURE_LEAKAGE" in validation_problems(_record(leakage_checks_passed=False), NOW)
    assert "LOWER_BOUND_BELOW_THRESHOLD" in validation_problems(_record(success_lower_bound=Decimal("0.80")), NOW)
    low = _record(effective_sample_size=Decimal("12"), independent_time_blocks=3)
    assert {"INSUFFICIENT_EFFECTIVE_SAMPLE", "INSUFFICIENT_TIME_BLOCKS"} <= set(validation_problems(low, NOW))
    assert "HOLDOUT_REUSED" in validation_problems(_record(holdout_reused_for_selection=True), NOW)


def _ev(prob: str, cost: str = "0.05") -> NetExpectedValue:
    return NetExpectedValue.from_record(_record(), probability=Decimal(prob), one_r=USD("1"),
                                        round_trip_cost=USD(cost))


def test_evidence_gate_fails_closed_and_scopes() -> None:
    kw = dict(session_key=_key(), session_threshold=Decimal("0.85"), broker_name="demo", spec=_spec(), now=NOW)
    ev = lambda p: dict(kw, expected_value=_ev(p))  # noqa: E731
    assert evidence_gate(_signal("0.9"), mode=Mode.BROKER_DEMO, record=None, **ev("0.9")).code == "INSUFFICIENT_EVIDENCE"
    assert evidence_gate(_signal("0.9"), mode=Mode.BROKER_DEMO, record=_record(), **ev("0.9")).allowed
    assert evidence_gate(_signal("0.86"), mode=Mode.PAPER, record=_record(), **ev("0.86")).code == "CONFIDENCE_BELOW_THRESHOLD"
    assert evidence_gate(_signal(None), mode=Mode.PAPER, record=_record(), **ev("0.9")).code == "UNCALIBRATED_SCORE"
    # 0.9*0.6 - 0.1*1.1 = 0.43R gross; a 0.50 cost consumes it -> COSTS_EXCEED_EDGE
    costly = dict(kw, expected_value=_ev("0.9", cost="0.50"))
    assert evidence_gate(_signal("0.9"), mode=Mode.PAPER, record=_record(), **costly).code == "COSTS_EXCEED_EDGE"
    poor = NetExpectedValue(probability=Decimal("0.9"), expected_win=USD("0.05"), expected_loss=USD("1"),
                            round_trip_cost=USD("0"))
    assert evidence_gate(_signal("0.9"), mode=Mode.PAPER, record=_record(),
                         **dict(kw, expected_value=poor)).code == "NEGATIVE_EXPECTED_VALUE"
    missing = dict(kw, expected_value=None)
    assert evidence_gate(_signal("0.9"), mode=Mode.PAPER, record=_record(), **missing).code == "NEGATIVE_EXPECTED_VALUE"
    crypto = _record(key=_key(MarketType.CRYPTO_SPOT))
    assert evidence_gate(_signal("0.9"), mode=Mode.PAPER, record=crypto, **ev("0.9")).code == "MODEL_SCOPE_MISMATCH"
    weak = _record(effective_sample_size=Decimal("10"))
    assert evidence_gate(_signal("0.95"), mode=Mode.PAPER, record=weak, **ev("0.95")).code == "INSUFFICIENT_EVIDENCE"
    research = evidence_gate(_signal(None), mode=Mode.RESEARCH_SIMULATION, record=None, **dict(kw, expected_value=None))
    assert research.allowed and research.code == "RESEARCH_UNVALIDATED"
    assert evidence_gate(_signal("0.99"), mode=Mode.LIVE, record=_record(), **ev("0.99")).code == "LIVE_DISABLED"


def test_research_spec_and_signal_rules() -> None:
    spec_kw: dict[str, object] = dict(
        spec_id="eurusd-baseline", version="1", title="baseline", market_type=MarketType.FOREX,
        trading_style=TradingStyle.INTRADAY, instruments=("EURUSD",), directions=(Direction.LONG, Direction.SHORT),
        decision_frequency=timedelta(minutes=5), feature_lookbacks={"ret": timedelta(hours=1)},
        entry_predicate="close > 20-bar high", entry_order_type=OrderType.MARKET, stop_calculation="1.5 ATR",
        take_profit_calculation="1.0 ATR", max_hold=timedelta(hours=4),
        timeout_treatment=TimeoutTreatment.EXIT_AT_MARKET_COUNTS_AS_FAILURE, trading_schedule="London/NY",
        cost_model_id="demo", event_policy_id=None, invalidation_conditions=("spread > 2 pips",),
        success_event="TP before SL within max_hold", code_revision="abc", frozen_at=NOW,
        data_freshness=DataFreshnessPolicy(max_quote_age_ms=1000, max_quote_event_age_ms=2000),
    )
    spec = ResearchSpec(**spec_kw)  # type: ignore[arg-type]
    other = ResearchSpec(**(spec_kw | {"entry_predicate": "close > 50-bar high"}))  # type: ignore[arg-type]
    assert spec.content_hash() != other.content_hash() and spec.research_hypothesis
    with pytest.raises(ValueError):
        ResearchSpec(**(spec_kw | {"market_type": MarketType.CRYPTO_SPOT}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _bad_uncalibrated()
    with pytest.raises(ValueError):
        _future_inputs()


def _bad_uncalibrated() -> EntrySignal:
    return EntrySignal(key=_key(), research_spec_id="x", research_spec_hash="h", canonical_symbol="EURUSD",
                       direction=Direction.LONG, probability_source=ProbabilitySource.NONE,
                       calibrated_probability=Decimal("0.9"), expected_net_value_r=None, stop_loss=Decimal("1"),
                       take_profit=None, max_holding_seconds=60, generated_at=NOW, inputs_as_of=NOW)


def _future_inputs() -> EntrySignal:
    return EntrySignal(key=_key(), research_spec_id="x", research_spec_hash="h", canonical_symbol="EURUSD",
                       direction=Direction.LONG, probability_source=ProbabilitySource.NONE,
                       calibrated_probability=None, expected_net_value_r=None, stop_loss=Decimal("1"),
                       take_profit=None, max_holding_seconds=60, generated_at=NOW,
                       inputs_as_of=NOW + timedelta(seconds=1))


# -- accounting: target, outcome, amendments ---------------------------------------------------------------


def _snap(open_positions: int, realised: str, unreal: str, exit_costs: str = "0", **kw: object) -> SessionEquitySnapshot:
    z = USD("0")
    return SessionEquitySnapshot(
        session_id="s", currency="USD", as_of=NOW, allocation=USD("10"), realised_pnl=USD(realised),
        unrealized_pnl=USD(unreal), unattributed_costs=z, fees_total=z, financing_total=z, margin_used=z,
        notional_exposure=z, estimated_exit_costs=USD(exit_costs), planned_stop_risk=z,
        open_positions=open_positions, closed_trades=1, wins=1, losses=0, all_realised_confirmed=True,
        **kw,  # type: ignore[arg-type]
    )


TARGET = FrozenTarget(session_id="s", currency="USD", allocation=USD("10"), target_net_profit=USD("100"),
                      required_ending_equity=USD("110"), maximum_session_loss=USD("10"), frozen_at=NOW)


def test_target_uses_exit_costs_staleness_and_unresolved() -> None:
    assert evaluate_target(_snap(1, "0", "100.10"), TARGET, False).status is TargetStatus.REACHED_ESTIMATED
    assert evaluate_target(_snap(1, "0", "100.10", "0.20"), TARGET, False).status is TargetStatus.NOT_REACHED
    stale = _snap(1, "0", "150", stale=True, stale_reasons=("EURUSD quote stale",))
    assert evaluate_target(stale, TARGET, False).status is TargetStatus.UNRESOLVED
    pending = _snap(0, "100", "0", unresolved_order_outcomes=1)
    assert evaluate_target(pending, TARGET, True).status is TargetStatus.UNRESOLVED
    with pytest.raises(ValueError):
        _snap(0, "1", "0", stale=True)  # stale must say why


def test_outcome_and_post_completion_amendment() -> None:
    ev = evaluate_target(_snap(0, "100.00", "0"), TARGET, True)
    outcome = classify_outcome(SessionEndReason.TARGET_TRIGGERED, ev, target_triggered=True)
    assert outcome is SessionOutcome.TARGET_ACHIEVED
    missed = evaluate_target(_snap(0, "99.50", "0"), TARGET, True)
    assert classify_outcome(SessionEndReason.TARGET_TRIGGERED, missed,
                            target_triggered=True) is SessionOutcome.TARGET_TRIGGERED_BUT_NOT_ACHIEVED
    report = SessionReport(session_id="s", stop_reason=SessionEndReason.TARGET_TRIGGERED, target_triggered=True,
                           outcome=outcome, final_equity=USD("110.00"), required_ending_equity=USD("110"),
                           completed_at=NOW)
    fee = LedgerAmendment(amendment_id="a1", session_id="s", kind=AmendmentKind.LATE_FEE, amount=USD("-0.05"),
                          source_id="deal-9", reason="late commission", recorded_at=NOW, occurred_at=NOW)
    amended = amend_report(report, fee)
    assert amended.outcome is SessionOutcome.TARGET_TRIGGERED_BUT_NOT_ACHIEVED
    assert amended.amendments[0].previous_outcome is SessionOutcome.TARGET_ACHIEVED
    assert amend_report(amended, fee) is amended  # idempotent


# -- dashboard / decision DTOs -----------------------------------------------------------------------------


def test_performance_zero_denominator_safety() -> None:
    z = USD("0")
    empty = PerformanceStats(mode=Mode.PAPER, currency="USD", as_of=NOW, sample_size=0, wins=0, losses=0,
                             max_drawdown=z, net_pnl=z)
    assert empty.win_rate is None and empty.net_expectancy is None
    with pytest.raises(ValidationError):
        PerformanceStats(mode=Mode.PAPER, currency="USD", as_of=NOW, sample_size=0, wins=0, losses=0,
                         win_rate=Decimal("0"), max_drawdown=z, net_pnl=z)
    with pytest.raises(ValidationError):
        PerformanceStats(mode=Mode.PAPER, currency="USD", as_of=NOW, sample_size=3, wins=3, losses=0,
                         profit_factor=Decimal("99"), max_drawdown=z, net_pnl=z)


def test_readiness_panel_and_decisions() -> None:
    items = tuple(ReadinessItem(category=c, status=ReadinessStatus.OK, code="OK", cause="ok", as_of=NOW)
                  for c in READINESS_CATEGORIES)
    ReadinessPanel(items=items, entries_allowed=True, as_of=NOW)
    with pytest.raises(ValidationError):
        ReadinessItem(category=READINESS_CATEGORIES[2], status=ReadinessStatus.BLOCKED, code="INSUFFICIENT_EVIDENCE",
                      cause="no approved validation", as_of=NOW)  # next_action missing
    with pytest.raises(ValidationError):
        ReadinessPanel(items=items[:-1], entries_allowed=False, as_of=NOW)
    no_trade = DecisionRecord(decision_id="d1", session_id="s", mode=Mode.PAPER, decided_at=NOW,
                              canonical_symbol="EURUSD", direction=Direction.LONG, strategy_version="b@1",
                              model_version=None, research_spec_id="b", calibrated_probability=None,
                              expected_net_outcome=None, cost_estimate=USD("0.02"), risk_reservation=None,
                              outcome=DecisionOutcome.NO_TRADE, reasons=(NoTradeReason.INSUFFICIENT_EVIDENCE,),
                              explanation="No approved validation evidence covers EURUSD LONG.")
    assert no_trade.reasons == (gate_code_to_reason("INSUFFICIENT_EVIDENCE"),)
    with pytest.raises(ValidationError):
        DecisionRecord(**(no_trade.model_dump() | {"reasons": ()}))
    with pytest.raises(ValidationError):  # approved entries must reference a reservation
        DecisionRecord(**(no_trade.model_dump() | {"outcome": DecisionOutcome.ENTRY_APPROVED, "reasons": ()}))


# -- paper realism + persistence record -------------------------------------------------------------------


def test_fill_policy_and_session_record(forex_demo_config: SessionConfig) -> None:
    with pytest.raises(ValueError):
        FillPolicy(policy_id="p", latency_ms=50, fill_on_same_bar_close=True)
    assert FillPolicy(policy_id="p", latency_ms=50).policy_hash() == FillPolicy(policy_id="p", latency_ms=50).policy_hash()
    with pytest.raises(ValueError):
        SessionRecord(session_id="s", config=forex_demo_config, state=S.COMPLETED, version=1, created_at=NOW)
    with pytest.raises(ValueError):
        SessionRecord(session_id="s", config=forex_demo_config, state=S.RUNNING, version=1, created_at=NOW,
                      controls=STARTED)  # started without started_at/config_hash


# -- sandbox switch ----------------------------------------------------------------------------------------


@pytest.mark.demo_sandbox
def test_demo_sandbox_is_skipped_without_switch() -> None:
    import os

    assert os.environ.get("ULTRON_DEMO_SANDBOX") == "1"  # only reached when the switch is on


def test_live_host_never_in_sandbox_allow_list() -> None:
    from tests.conftest import DEMO_SANDBOX_HOSTS

    assert "live.ctraderapi.com" not in DEMO_SANDBOX_HOSTS
