"""WP-S tests: simulator realism, T23, S10, S11, S12."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.brokers.base import OrderRequest, ProtectionSpec, Quote
from backend.brokers.paper.fixtures import paper_instrument_specs
from backend.brokers.paper.policy import CandleAmbiguity, FillPolicy
from backend.brokers.paper.simulator import PaperSimulator
from backend.core.enums import (
    BrokerEnvironment,
    Direction,
    ExecutionEventKind,
    MarketType,
    Mode,
    OrderIntent,
    OrderOutcome,
    OrderType,
    Provider,
    TradingStyle,
)
from backend.core.money import Money
from backend.data.base import Bar, PriceSide
from backend.research.bar_replay import ReplayOutcome, label_trade
from backend.strategies.base import EntrySignal, ProbabilitySource, StrategyKey
from backend.strategies.baselines import spec_for_version
from backend.validation.base import (
    CalibrationEvidence,
    DataSplits,
    DatasetIdentity,
    EffectiveSamplePolicy,
    LowerBoundMethod,
    LowerBoundPolicy,
    ModelValidationRecord,
    NetExpectedValue,
    Period,
    StressCase,
    ValidationScope,
    ValidationStatus,
    evidence_gate,
    validation_problems,
)

UTC = timezone.utc
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)  # Wednesday, FX open
SID = "0123456789abcdef0123456789abcdef"


def _sim(policy: FillPolicy | None = None) -> tuple[PaperSimulator, list]:
    specs = paper_instrument_specs("x")
    sim = PaperSimulator(account_id="sim-1", session_id=SID, account_currency="USD", initial_balance=Decimal("10000"),
                         specs=specs, fill_policy=policy or FillPolicy(policy_id="t", latency_ms=200), seed=1)
    events: list = []

    async def h(ev):
        events.append(ev)

    sim.set_event_handler(h)
    return sim, events


def _q(sim: PaperSimulator, bid: str, ask: str, at: datetime, sym: str = "EURUSD", size: str | None = None) -> Quote:
    return Quote(instrument_id=sim.instrument_id(sym), bid=Decimal(bid), ask=Decimal(ask), time=at, received_at=at,
                 bid_size=Decimal(size) if size else None, ask_size=Decimal(size) if size else None)


def _order(sim: PaperSimulator, qty: str, at: datetime, direction=Direction.LONG, sl_dist: str | None = "0.00100",
           tp_dist: str | None = None) -> OrderRequest:
    prot = ProtectionSpec(stop_loss_distance=Decimal(sl_dist) if sl_dist else None,
                          take_profit_distance=Decimal(tp_dist) if tp_dist else None)
    return OrderRequest(client_order_id="U2-0123456789ab-1-aaaaaa", session_id=SID, account_id="sim-1",
                        instrument_id=sim.instrument_id("EURUSD"), canonical_symbol="EURUSD", intent=OrderIntent.OPEN,
                        direction=direction, order_type=OrderType.MARKET, quantity=Decimal(qty), created_at=at,
                        protection=prot)


async def test_no_look_ahead_fill_and_executable_side() -> None:
    sim, ev = _sim()
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0))
    r = await sim.place_order(_order(sim, "1000", T0))
    assert r.outcome is OrderOutcome.ACCEPTED
    await sim.on_quote(_q(sim, "1.08100", "1.08110", T0 + timedelta(milliseconds=100)))  # before latency
    assert not await sim.open_positions()
    await sim.on_quote(_q(sim, "1.08200", "1.08210", T0 + timedelta(milliseconds=300)))
    (pos,) = await sim.open_positions()
    assert pos.entry_price == Decimal("1.08210")  # ask of the first eligible quote, not the decision quote
    assert pos.stop_loss == Decimal("1.08110")
    assert any(e.kind is ExecutionEventKind.ORDER_FILLED for e in ev)


async def test_stop_gap_fills_beyond_stop_and_financing_accrues() -> None:
    sim, ev = _sim(FillPolicy(policy_id="t", latency_ms=0))
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0))
    await sim.place_order(_order(sim, "10000", T0))
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0 + timedelta(seconds=1)))
    (pos,) = await sim.open_positions()
    # cross the 21:00 UTC rollover while open
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0 + timedelta(hours=9, minutes=1)))
    (pos,) = await sim.open_positions()
    assert pos.accrued_financing is not None and pos.accrued_financing.amount > 0  # long pays (swap -0.65 pips)
    assert any(e.kind is ExecutionEventKind.FINANCING_CHARGED for e in ev)
    await sim.on_quote(_q(sim, "1.07500", "1.07510", T0 + timedelta(hours=9, minutes=2)))  # gap through SL 1.0791
    assert not await sim.open_positions()
    closing = [e.deal for e in ev if e.deal is not None and e.deal.is_closing][-1]
    assert closing.execution_price == Decimal("1.07500") < Decimal("1.07910")


async def test_partial_fill_beyond_top_of_book_and_close_quantity_guard() -> None:
    sim, ev = _sim(FillPolicy(policy_id="t", latency_ms=0))
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0, size="3000"))
    await sim.place_order(_order(sim, "5000", T0))
    await sim.on_quote(_q(sim, "1.08000", "1.08010", T0 + timedelta(seconds=1), size="3000"))
    (pos,) = await sim.open_positions()
    assert pos.quantity == Decimal("3000")
    kinds = [e.kind for e in ev]
    assert ExecutionEventKind.ORDER_PARTIALLY_FILLED in kinds and ExecutionEventKind.ORDER_CANCELLED in kinds
    bad = await sim.close_position(pos.position_id, Decimal("3000"), expected_position_quantity=Decimal("5000"),
                                   local_ref="x")
    assert bad.outcome is OrderOutcome.REJECTED and bad.sent_to_broker is False


async def test_market_closed_no_fill_then_expiry() -> None:
    sim, ev = _sim(FillPolicy(policy_id="t", latency_ms=0))
    sat = datetime(2026, 11, 28, 12, tzinfo=UTC)
    await sim.on_quote(_q(sim, "1.08000", "1.08010", sat))
    await sim.place_order(_order(sim, "1000", sat))
    await sim.on_quote(_q(sim, "1.08000", "1.08010", sat + timedelta(seconds=40)))
    assert not await sim.open_positions()
    assert any(e.kind is ExecutionEventKind.ORDER_EXPIRED for e in ev)


def _bar(start: datetime, o: str, h: str, l: str, c: str) -> Bar:
    return Bar(canonical_symbol="EURUSD", resolution=timedelta(minutes=1), start=start,
               end=start + timedelta(minutes=1), side=PriceSide.BID, open=Decimal(o), high=Decimal(h), low=Decimal(l),
               close=Decimal(c))


@pytest.mark.scenario(12)
def test_s12_candle_ambiguity_never_awards_a_win() -> None:
    bars = [_bar(T0, "1.0800", "1.0830", "1.0770", "1.0810")]  # both 1.0780 stop and 1.0820 target inside
    stop_first = label_trade(direction=Direction.LONG, entry_at=T0, stop=Decimal("1.0780"), target=Decimal("1.0820"),
                             bars=bars, max_hold=timedelta(minutes=15), ambiguity=CandleAmbiguity.STOP_FIRST)
    assert stop_first.outcome is ReplayOutcome.STOP_LOSS and stop_first.ambiguous
    rejected = label_trade(direction=Direction.LONG, entry_at=T0, stop=Decimal("1.0780"), target=Decimal("1.0820"),
                           bars=bars, max_hold=timedelta(minutes=15), ambiguity=CandleAmbiguity.REJECT_SAMPLE)
    assert rejected.outcome is ReplayOutcome.REJECTED_AMBIGUOUS
    gap = label_trade(direction=Direction.LONG, entry_at=T0, stop=Decimal("1.0780"), target=Decimal("1.0820"),
                      bars=[_bar(T0, "1.0750", "1.0760", "1.0740", "1.0755")], max_hold=timedelta(minutes=15),
                      ambiguity=CandleAmbiguity.STOP_FIRST)
    assert gap.exit_price == Decimal("1.0750")  # gap loss beyond the planned stop


# ---------------------------------------------------------------- evidence
def _key(market=MarketType.FOREX, style=TradingStyle.SCALPING, provider=Provider.SIMULATED,
         version="eurusd-baseline@1") -> StrategyKey:
    return StrategyKey(market_type=market, trading_style=style, provider=provider, strategy_version=version,
                       model_version="m1")


def _record(*, key: StrategyKey, effective: str = "400", blocks: int = 30, overlap: bool = False,
            leakage_ok: bool = True) -> ModelValidationRecord:
    spec = spec_for_version("eurusd-baseline@1", TradingStyle.SCALPING)
    d = datetime(2025, 1, 1, tzinfo=UTC)
    train = Period(start=d, end=d + timedelta(days=200))
    cal_start = train.end + timedelta(days=2) if not overlap else train.end - timedelta(days=10)
    calib = Period(start=cal_start, end=cal_start + timedelta(days=60))
    test = Period(start=calib.end + timedelta(days=2), end=calib.end + timedelta(days=90))
    declared = d
    return ModelValidationRecord(
        record_id="r1", key=key, research_spec_id=spec.spec_id, research_spec_hash=spec.content_hash(),
        scope=ValidationScope(market_type=key.market_type, trading_style=key.trading_style, provider=key.provider,
                              broker_name=None, instruments=frozenset({"EURUSD", "BTCUSDT"}),
                              directions=frozenset({Direction.LONG, Direction.SHORT})),
        dataset=DatasetIdentity(dataset_id="ds", source="test", licence="test", first_timestamp=d,
                                last_timestamp=test.end, resolution="tick", bid_ask=True, candle_only=False,
                                feature_definitions=("range",), code_revision="x"),
        splits=DataSplits(train=train, calibration=calib, test=test, embargo=timedelta(days=1),
                          label_horizon=timedelta(minutes=15), max_feature_lookback=timedelta(minutes=20),
                          walk_forward_folds=3, test_evaluated_at=test.end + timedelta(days=1)),
        label_definition=spec.success_event, cost_definition="broker-metadata-v1",
        calibration=CalibrationEvidence(method="isotonic", reliability_plot_ref="x", brier_score=Decimal("0.1"),
                                        log_loss=Decimal("0.3")),
        eligible_predictions=1000, executed_trades=500, independent_time_blocks=blocks,
        effective_sample_size=Decimal(effective), traded_region_min_probability=Decimal("0.9"),
        observed_success_rate=Decimal("0.93"), success_lower_bound=Decimal("0.88"),
        lower_bound_policy=LowerBoundPolicy(confidence_level=Decimal("0.95"), method=LowerBoundMethod.BLOCK_BOOTSTRAP,
                                            block_length=timedelta(days=1), justification="x", declared_at=declared),
        effective_sample_policy=EffectiveSamplePolicy(min_effective_samples=300, min_independent_time_blocks=20,
                                                      block_definition="day", justification="x", declared_at=declared),
        oos_net_expectancy_r=Decimal("0.1"), oos_avg_win_gross_r=Decimal("1"), oos_avg_loss_gross_r=Decimal("1"),
        observed_net_positive_rate=Decimal("0.9"), oos_max_drawdown_r=Decimal("5"), oos_profit_factor=Decimal("1.5"),
        oos_turnover=Decimal("1"), oos_exposure_fraction=Decimal("0.1"), fee_assumptions="x", spread_assumptions="x",
        slippage_assumptions="x", rejected_orders=0, timeout_outcomes=0,
        stress_cases=(StressCase(name="2x spread", spread_multiplier=Decimal(2), commission_multiplier=Decimal(1),
                                 extra_latency_ms=100, extra_slippage_bps=Decimal(1), pass_criteria="EV>0",
                                 criteria_declared_at=declared, net_expectancy=Decimal("0.05"), passed=True),),
        trials_recorded=3, trial_registry_ref="x", holdout_reused_for_selection=False,
        leakage_checks_passed=leakage_ok, status=ValidationStatus.APPROVED, created_at=d, approved_at=d,
        approved_by="tester", expires_at=datetime(2027, 6, 1, tzinfo=UTC), review_rules=("monthly",),
    )


def _signal(key: StrategyKey, prob: str = "0.95") -> EntrySignal:
    spec = spec_for_version("eurusd-baseline@1", TradingStyle.SCALPING)
    return EntrySignal(key=key, research_spec_id=spec.spec_id, research_spec_hash=spec.content_hash(),
                       canonical_symbol="EURUSD", direction=Direction.LONG,
                       probability_source=ProbabilitySource.CALIBRATED_MODEL, calibrated_probability=Decimal(prob),
                       expected_net_value_r=Decimal("0.2"), stop_loss=Decimal("1.07"), take_profit=Decimal("1.09"),
                       max_holding_seconds=900, generated_at=T0, inputs_as_of=T0, features={})


def _ev(prob: str = "0.95") -> NetExpectedValue:
    return NetExpectedValue(probability=Decimal(prob), expected_win=Money(Decimal("1"), "USD"),
                            expected_loss=Money(Decimal("1"), "USD"), round_trip_cost=Money(Decimal("0.05"), "USD"))


@pytest.mark.acceptance(23)
def test_t23_crypto_model_confidence_cannot_authorise_forex() -> None:
    spec = spec_for_version("eurusd-baseline@1", TradingStyle.SCALPING)
    forex_key = _key()
    crypto_record = _record(key=_key(market=MarketType.CRYPTO_SPOT))
    g = evidence_gate(_signal(forex_key), mode=Mode.PAPER, record=crypto_record, session_key=forex_key,
                      session_threshold=Decimal("0.85"), expected_value=_ev(), broker_name=None, spec=spec, now=T0)
    assert not g.allowed
    # a crypto-keyed signal cannot enter a forex session either
    g2 = evidence_gate(_signal(_key(market=MarketType.CRYPTO_SPOT)), mode=Mode.PAPER, record=crypto_record,
                       session_key=forex_key, session_threshold=Decimal("0.85"), expected_value=_ev(), broker_name=None,
                       spec=spec, now=T0)
    assert g2.code == "MODEL_SCOPE_MISMATCH"
    # sanity: the matching forex record does pass all structural checks
    assert validation_problems(_record(key=forex_key), T0) == ()


@pytest.mark.scenario(10)
def test_s10_low_data_confidence_cannot_unlock_operational_trading() -> None:
    spec = spec_for_version("eurusd-baseline@1", TradingStyle.SCALPING)
    key = _key()
    thin = _record(key=key, effective="12", blocks=3)
    probs = validation_problems(thin, T0)
    assert "INSUFFICIENT_EFFECTIVE_SAMPLE" in probs and "INSUFFICIENT_TIME_BLOCKS" in probs
    g = evidence_gate(_signal(key, "0.99"), mode=Mode.BROKER_DEMO, record=thin, session_key=key,
                      session_threshold=Decimal("0.85"), expected_value=_ev("0.99"), broker_name=None, spec=spec, now=T0)
    assert not g.allowed
    # no record at all: fails closed
    g0 = evidence_gate(_signal(key), mode=Mode.PAPER, record=None, session_key=key, session_threshold=Decimal("0.85"),
                       expected_value=_ev(), broker_name=None, spec=spec, now=T0)
    assert not g0.allowed


@pytest.mark.scenario(11)
def test_s11_overlap_or_leakage_fails_validation() -> None:
    key = _key()
    assert "SPLIT_OVERLAP" in validation_problems(_record(key=key, overlap=True), T0)
    assert "FEATURE_LEAKAGE" in validation_problems(_record(key=key, leakage_ok=False), T0)


def test_baseline_signals_never_carry_a_fabricated_probability() -> None:
    spec = spec_for_version("eurusd-baseline@1", TradingStyle.SCALPING)
    assert spec.research_hypothesis and not spec.is_no_trade_reference
    with pytest.raises(ValueError):
        EntrySignal(key=_key(), research_spec_id=spec.spec_id, research_spec_hash=spec.content_hash(),
                    canonical_symbol="EURUSD", direction=Direction.LONG, probability_source=ProbabilitySource.NONE,
                    calibrated_probability=Decimal("0.9"), expected_net_value_r=None, stop_loss=Decimal("1"),
                    take_profit=None, max_holding_seconds=60, generated_at=T0, inputs_as_of=T0, features={})


_ = BrokerEnvironment
