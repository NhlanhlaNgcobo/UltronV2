"""WP-A acceptance tests: T5-T13, T19, T25 and scenarios S6, S9, S16."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from backend.accounting.base import AmendmentKind, LedgerAmendment
from backend.accounting.forex import ForexValuation
from backend.accounting.spot import SpotValuation
from backend.accounting.target_monitor import TargetMonitor, freeze_target
from backend.brokers.paper.fixtures import paper_instrument_specs
from backend.core.enums import Direction, Ownership, TargetStatus
from backend.core.money import Money
from backend.risk.base import ConversionPurpose, SizingBlockerCode, SizingRequest
from backend.risk.margin import RuleMarginCalculator
from backend.risk.sizing import DefaultPositionSizer

from money_helpers import SESSION, T0, Market, deal, make_ledger, position  # type: ignore[import-not-found]

USD = "USD"


def _sizing(market: Market, sym: str, direction: Direction, stop: str, *, allocation="10", leverage="1",
            risk="1", allowance="10", free_margin="1000", equity="1000", acct=USD, **kw) -> SizingRequest:
    spec = market.spec(sym)
    q = market.quotes[spec.broker_instrument_id]
    return SizingRequest(
        instrument=spec, direction=direction, quote=q, stop_loss_price=Decimal(stop), take_profit_price=None,
        account_currency=acct, session_allocation=Money(Decimal(allocation), acct),
        per_trade_risk_limit=Money(Decimal(risk), acct),
        remaining_session_loss_allowance=Money(Decimal(allowance), acct),
        effective_leverage_cap=Decimal(leverage), current_notional_exposure=Money.zero(acct),
        free_margin=Money(Decimal(free_margin), acct) if free_margin is not None else None,
        margin_buffer_ratio=Decimal("0.5"), slippage_allowance_bps=Decimal("1"),
        broker_equity=Money(Decimal(equity), acct) if equity is not None else None, **kw,
    )


def _size(market, req):
    return DefaultPositionSizer().size(req, market.converter, RuleMarginCalculator())


@pytest.mark.acceptance(5)
def test_t5_ten_plus_hundred_requires_110() -> None:
    t = freeze_target(session_id="s", currency=USD, allocation=Money(Decimal("10.00"), USD),
                      target_net_profit=Money(Decimal("100.00"), USD), maximum_session_loss=Money(Decimal("10"), USD),
                      frozen_at=T0)
    assert t.required_ending_equity == Money(Decimal("110.00"), USD)


@pytest.mark.acceptance(6)
def test_t6_spread_commission_financing_reduce_equity(market: Market) -> None:
    led = make_ledger(market)
    market.set("EURUSD", "1.08000", "1.08010")
    led.record_deal(deal(market, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="1000",
                         price="1.08010", closing=False, commission="0.04"))
    val = ForexValuation().value_position(position(market, sym="EURUSD", direction=Direction.LONG, qty="1000",
                                                   entry="1.08010"),
                                          market.spec("EURUSD"), market.quotes[market.spec("EURUSD").broker_instrument_id],
                                          USD, market.converter, market.now)
    led.mark_to_market([val], market.now, unresolved_order_outcomes=0)
    snap = led.snapshot(market.now)
    # spread: long valued at bid -> -0.10 USD; commission 0.04 settled; closing commission estimated
    assert snap.unrealized_pnl == Money(Decimal("-0.10000"), USD)
    assert snap.fees_total == Money(Decimal("0.04"), USD)
    assert snap.estimated_exit_costs.amount > 0
    before = snap.equity
    led.book_financing("p1", Money(Decimal("0.03"), USD), market.now)
    after = led.snapshot(market.now).equity
    assert before - after == Money(Decimal("0.03"), USD)
    assert snap.equity == Money(Decimal("10"), USD) - Money(Decimal("0.10"), USD) - Money(Decimal("0.04"), USD) \
        - snap.estimated_exit_costs


@pytest.mark.acceptance(7)
def test_t7_margin_is_not_an_expense(market: Market) -> None:
    led = make_ledger(market)
    market.set("EURUSD", "1.08000", "1.08000")
    led.record_deal(deal(market, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="1000",
                         price="1.08000", closing=False))
    spec = market.spec("EURUSD")
    v = ForexValuation().value_position(position(market, sym="EURUSD", direction=Direction.LONG, qty="1000",
                                                 entry="1.08000"), spec, market.quotes[spec.broker_instrument_id],
                                        USD, market.converter, market.now)
    led.mark_to_market([v], market.now, unresolved_order_outcomes=0)
    e1 = led.snapshot(market.now).equity
    led.set_margin_used(Money(Decimal("36"), USD))
    s2 = led.snapshot(market.now)
    assert s2.margin_used == Money(Decimal("36"), USD)
    assert s2.equity == e1


@pytest.mark.acceptance(8)
def test_t8_notional_is_not_cash_spent(market: Market) -> None:
    led = make_ledger(market)
    market.set("EURUSD", "1.08000", "1.08000")
    led.record_deal(deal(market, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="10000",
                         price="1.08000", closing=False))
    spec = market.spec("EURUSD")
    v = ForexValuation().value_position(position(market, sym="EURUSD", direction=Direction.LONG, qty="10000",
                                                 entry="1.08000"), spec, market.quotes[spec.broker_instrument_id],
                                        USD, market.converter, market.now)
    led.mark_to_market([v], market.now, unresolved_order_outcomes=0)
    snap = led.snapshot(market.now)
    assert snap.notional_exposure == Money(Decimal("10800.00000"), USD)
    # equity is allocation minus only the estimated exit commission - not minus 10,800
    assert snap.equity == Money(Decimal("10"), USD) - snap.estimated_exit_costs


@pytest.mark.acceptance(9)
def test_t9_non_usd_account_conversion_and_frozen_target() -> None:
    m = Market(account_id="paper-fx-ZAR")
    m.set("USDZAR", "18.00000", "18.00200")
    m.set("EURUSD", "1.08000", "1.08000")
    led = make_ledger(m, currency="ZAR", allocation="200", target="1800", max_loss="200")
    assert led.target.required_ending_equity == Money(Decimal("2000"), "ZAR")
    led.record_deal(deal(m, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08000",
                         closing=False, currency="ZAR"))
    m.set("EURUSD", "1.08100", "1.08110")
    spec = m.spec("EURUSD")
    v = ForexValuation().value_position(position(m, sym="EURUSD", direction=Direction.LONG, qty="1000",
                                                 entry="1.08000"), spec, m.quotes[spec.broker_instrument_id],
                                        "ZAR", m.converter, m.now)
    # 1000 * 0.001 = 1 USD profit, converted at the long-valuation (bid) side 18.0
    assert v.unrealized_pnl == Money(Decimal("18.000000"), "ZAR")
    m.set("USDZAR", "19.00000", "19.00200")
    assert led.target.required_ending_equity == Money(Decimal("2000"), "ZAR")  # rates move, target does not


@pytest.mark.acceptance(10)
def test_t10_long_and_short_use_executable_close_side(market: Market) -> None:
    market.set("EURUSD", "1.10000", "1.10020")
    spec = market.spec("EURUSD")
    q = market.quotes[spec.broker_instrument_id]
    fv = ForexValuation()
    long_v = fv.value_position(position(market, sym="EURUSD", direction=Direction.LONG, qty="1000",
                                        entry="1.09000"), spec, q, USD, market.converter, market.now)
    short_v = fv.value_position(position(market, sym="EURUSD", direction=Direction.SHORT, qty="1000",
                                         entry="1.11000", pid="p2"), spec, q, USD, market.converter, market.now)
    assert long_v.executable_close_price == Decimal("1.10000")  # bid
    assert short_v.executable_close_price == Decimal("1.10020")  # ask
    assert long_v.unrealized_pnl == Money(Decimal("10.00000"), USD)
    assert short_v.unrealized_pnl == Money(Decimal("9.80000"), USD)


@pytest.mark.acceptance(11)
def test_t11_minimum_volume_failure_skips_trade(market: Market) -> None:
    market.set("EURUSD", "1.08000", "1.08010")
    d = _size(market, _sizing(market, "EURUSD", Direction.LONG, "1.07900", leverage="1"))
    assert d.quantity is None and not d.ok
    codes = {b.code for b in d.blockers}
    assert SizingBlockerCode.BELOW_MINIMUM_VOLUME in codes
    assert SizingBlockerCode.LEVERAGE_CAP in codes  # 1,000 EUR ~ 1,080 USD notional vs 10 USD at 1x
    assert d.suggest_demo_mode
    assert d.stop_loss_distance == Decimal("0.00110")  # stop never shrunk


@pytest.mark.acceptance(12)
def test_t12_leverage_never_raised(market: Market) -> None:
    market.set("EURUSD", "1.08000", "1.08010")
    d = _size(market, _sizing(market, "EURUSD", Direction.LONG, "1.07900", allocation="100", leverage="30",
                              risk="5", allowance="100"))
    assert d.ok
    assert d.effective_leverage <= Decimal(30)
    assert d.notional_exposure <= Money(Decimal("3000"), USD)
    # the same request at the default 1x cap must never be upgraded
    d1 = _size(market, _sizing(market, "EURUSD", Direction.LONG, "1.07900", allocation="100", leverage="1",
                               risk="5", allowance="100"))
    assert d1.quantity is None and any(b.code is SizingBlockerCode.LEVERAGE_CAP for b in d1.blockers)


@pytest.mark.acceptance(13)
def test_t13_sizing_includes_conversion_and_minimum_commission() -> None:
    m = Market()
    m.set("USDJPY", "150.000", "150.020")
    spec = m.spec("USDJPY")
    d = DefaultPositionSizer().size(
        _sizing(m, "USDJPY", Direction.LONG, "149.920", allocation="1000", leverage="30", risk="5",
                allowance="1000"), m.converter, RuleMarginCalculator())
    assert d.ok and d.quantity >= spec.min_quantity
    # JPY loss converted with the conservative side (1/bid)
    jpy_rate = m.converter.rate("JPY", USD, ConversionPurpose.RISK).rate
    price_loss = d.quantity * d.stop_loss_distance * jpy_rate
    assert d.planned_loss_at_stop.amount > price_loss
    assert d.conversion == (spec.broker_instrument_id,)
    # a large per-fill minimum dominates the commission estimate
    from dataclasses import replace
    from backend.brokers.base import CommissionRule
    big_min = replace(spec, commission=replace(spec.commission, minimum=Money(Decimal("2.00"), USD)))
    m.specs["USDJPY"] = big_min
    d2 = DefaultPositionSizer().size(
        _sizing(m, "USDJPY", Direction.LONG, "149.920", allocation="1000", leverage="30", risk="5",
                allowance="1000"), m.converter, RuleMarginCalculator())
    assert d2.estimated_round_trip_commission >= Money(Decimal("4.00"), USD)
    assert d2.planned_loss_at_stop.amount <= Decimal("5")
    assert isinstance(CommissionRule, type)


@pytest.mark.acceptance(19)
def test_t19_rollover_charges_recorded_when_exit_delayed(market: Market) -> None:
    led = make_ledger(market)
    led.record_deal(deal(market, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="1000",
                         price="1.08000", closing=False))
    led.book_financing("p1", Money(Decimal("0.05"), USD), market.now)
    led.book_financing("p1", Money(Decimal("0.05"), USD), market.now)  # replay: no double booking
    led.book_financing("p1", Money(Decimal("0.12"), USD), market.now + timedelta(days=1))
    snap = led.snapshot(market.now)
    assert snap.financing_total == Money(Decimal("0.12"), USD)


@pytest.mark.acceptance(25)
@pytest.mark.scenario(9)
def test_t25_s9_target_on_estimates_missed_after_close(market: Market) -> None:
    led = make_ledger(market, allocation="10", target="1")  # required 11
    mon = TargetMonitor(led.target)
    led.record_deal(deal(market, deal_id="o1", sym="EURUSD", direction=Direction.LONG, qty="10000",
                         price="1.08000", closing=False, commission="0.38"))
    market.set("EURUSD", "1.08200", "1.08210")
    spec = market.spec("EURUSD")
    v = ForexValuation().value_position(position(market, sym="EURUSD", direction=Direction.LONG, qty="10000",
                                                 entry="1.08000"), spec, market.quotes[spec.broker_instrument_id],
                                        USD, market.converter, market.now)
    led.mark_to_market([v], market.now, unresolved_order_outcomes=0)
    first = mon.check(led.snapshot(market.now))
    assert first.evaluation.status is TargetStatus.REACHED_ESTIMATED and first.latch_target
    # actual close slips: fills lower than estimated
    led.record_deal(deal(market, deal_id="c1", sym="EURUSD", direction=Direction.LONG, qty="10000",
                         price="1.08100", closing=True, commission="0.38", pnl="1.00"))
    led.mark_to_market([], market.now, unresolved_order_outcomes=0)
    final = mon.check(led.snapshot(market.now))
    assert final.evaluation.status is TargetStatus.TRIGGERED_BUT_NOT_ACHIEVED
    assert final.evaluation.status is not TargetStatus.ACHIEVED


@pytest.mark.scenario(6)
def test_s6_duplicate_deal_events_do_not_duplicate_pnl_or_fees(market: Market) -> None:
    led = make_ledger(market)
    o = deal(market, deal_id="o1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08000",
             closing=False, commission="0.04")
    c = deal(market, deal_id="c1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08100",
             closing=True, commission="0.04", pnl="1.00")
    for d in (o, o, c, c, o):
        led.record_deal(d)
    led.mark_to_market([], market.now, unresolved_order_outcomes=0)
    s = led.snapshot(market.now)
    assert s.realised_pnl == Money(Decimal("1.00"), USD)
    assert s.fees_total == Money(Decimal("0.08"), USD)
    assert s.closed_trades == 1 and s.wins == 1
    assert len([e for e in led.entries() if e.entry_id.startswith("deal:")]) == 2


def test_closing_deal_before_opening_deal_is_realised_later(market: Market) -> None:
    led = make_ledger(market)
    c = deal(market, deal_id="c1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08100",
             closing=True, pnl="1.00")
    o = deal(market, deal_id="o1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08000",
             closing=False)
    led.record_deal(c)
    led.record_deal(o)
    led.mark_to_market([], market.now, unresolved_order_outcomes=0)
    assert led.snapshot(market.now).realised_pnl == Money(Decimal("1.00"), USD)


@pytest.mark.scenario(16)
def test_s16_unrelated_deposits_and_positions_cannot_improve_results(market: Market) -> None:
    led = make_ledger(market)
    unrelated = deal(market, deal_id="u1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08",
                     closing=True, pnl="500", ownership=Ownership.UNRELATED, session_id=None)
    with pytest.raises(ValueError):
        led.record_deal(unrelated)
    other = deal(market, deal_id="x1", sym="EURUSD", direction=Direction.LONG, qty="1000", price="1.08",
                 closing=False, ownership=Ownership.SESSION_OWNED, session_id="another-session")
    with pytest.raises(ValueError):
        led.record_deal(other)
    assert not hasattr(led, "record_deposit")
    assert led.snapshot(market.now).equity == Money(Decimal("10"), USD)


def test_late_fee_amendment_is_auditable(market: Market) -> None:
    led = make_ledger(market)
    a = LedgerAmendment(amendment_id="a1", session_id=SESSION, kind=AmendmentKind.LATE_FEE,
                        amount=Money(Decimal("-0.05"), USD), source_id="fee-9", reason="late commission",
                        recorded_at=market.now, occurred_at=market.now)
    assert led.record_amendment(a) is True
    assert led.record_amendment(a) is False
    assert led.snapshot(market.now).equity == Money(Decimal("9.95"), USD)


def test_spot_model_refuses_forex_and_shorts() -> None:
    m = Market(account_id="paper-crypto-USDT")
    m.set("BTCUSDT", "65000.00", "65010.00")
    spec = m.spec("BTCUSDT")
    sv = SpotValuation()
    p = position(m, sym="BTCUSDT", direction=Direction.SHORT, qty="0.001", entry="65000")
    with pytest.raises(ValueError):
        sv.value_position(p, spec, m.quotes[spec.broker_instrument_id], "USDT", m.converter, m.now)
    fx = paper_instrument_specs("x")["EURUSD"]
    with pytest.raises(ValueError):
        sv.value_position(position(m, sym="BTCUSDT", direction=Direction.LONG, qty="0.001", entry="65000"), fx,
                          m.quotes[spec.broker_instrument_id], "USDT", m.converter, m.now)


def test_stale_quote_makes_snapshot_stale_and_blocks_allowance(market: Market) -> None:
    led = make_ledger(market)
    led.record_deal(deal(market, deal_id="d1", sym="EURUSD", direction=Direction.LONG, qty="1000",
                         price="1.08000", closing=False))
    led.mark_to_market([], market.now, unresolved_order_outcomes=0)  # no valuation for an open position
    snap = led.snapshot(market.now)
    assert snap.stale and any(r.startswith("NO_VALUATION") for r in snap.stale_reasons)
    assert led.remaining_loss_allowance(market.now, pending_reservations=Money.zero(USD)) == Money.zero(USD)


def test_stale_conversion_blocks_sizing() -> None:
    m = Market()
    m.set("USDJPY", "150.000", "150.020", at=T0 - timedelta(seconds=30))
    d = DefaultPositionSizer().size(_sizing(m, "USDJPY", Direction.LONG, "149.900", allocation="1000",
                                            leverage="30", risk="5", allowance="1000"), m.converter,
                                    RuleMarginCalculator())
    assert d.quantity is None
    assert d.blockers[0].code is SizingBlockerCode.CONVERSION_STALE


def test_account_margin_headroom_blocks_when_unknown(market: Market) -> None:
    market.set("EURUSD", "1.08000", "1.08010")
    d = _size(market, _sizing(market, "EURUSD", Direction.LONG, "1.07900", allocation="100", leverage="30",
                              risk="5", allowance="100", equity=None))
    assert d.quantity is None
    assert any(b.code is SizingBlockerCode.ACCOUNT_MARGIN_HEADROOM for b in d.blockers)


def test_crypto_short_refused_and_long_sized() -> None:
    m = Market(account_id="paper-crypto-USDT")
    m.set("BTCUSDT", "65000.00", "65010.00")
    req_short = _sizing(m, "BTCUSDT", Direction.SHORT, "65500", acct="USDT", free_margin=None, equity=None)
    assert DefaultPositionSizer().size(req_short, m.converter, RuleMarginCalculator()).blockers[0].code \
        is SizingBlockerCode.DIRECTION_NOT_ALLOWED
    req_long = _sizing(m, "BTCUSDT", Direction.LONG, "64500", acct="USDT", free_margin=None, equity=None,
                       risk="0.5", allocation="10", allowance="5")
    d = DefaultPositionSizer().size(req_long, m.converter, RuleMarginCalculator())
    assert d.ok
    assert d.notional_exposure <= Money(Decimal("10"), "USDT")  # unleveraged
    assert d.planned_loss_at_stop <= Money(Decimal("0.5"), "USDT")
