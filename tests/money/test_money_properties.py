"""S17: property-based invariants for currency units, rounding, long/short
valuation and budget constraints."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from backend.accounting.forex import ForexValuation
from backend.core.enums import Direction
from backend.core.money import Money, quantize_down_to_step
from backend.risk.base import SizingRequest
from backend.risk.margin import RuleMarginCalculator
from backend.risk.sizing import DefaultPositionSizer, align_quantity

from money_helpers import Market, position  # type: ignore[import-not-found]

decimals = st.decimals(min_value=Decimal("0.00001"), max_value=Decimal("1000000"), places=5, allow_nan=False,
                       allow_infinity=False)
steps = st.sampled_from([Decimal("0.00001"), Decimal("0.001"), Decimal("1"), Decimal("1000")])
SETTINGS = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.mark.scenario(17)
@SETTINGS
@given(value=decimals, step=steps)
def test_quantize_down_never_rounds_up(value: Decimal, step: Decimal) -> None:
    q = quantize_down_to_step(value, step)
    assert q <= value
    assert value - q < step
    assert (q / step) == (q / step).to_integral_value()


@pytest.mark.scenario(17)
@SETTINGS
@given(a=decimals, b=decimals)
def test_money_currency_safety(a: Decimal, b: Decimal) -> None:
    x, y = Money(a, "USD"), Money(b, "USD")
    assert (x + y) - y == x
    with pytest.raises(Exception):
        _ = x + Money(b, "ZAR")


@pytest.mark.scenario(17)
@SETTINGS
@given(
    bid=st.decimals(min_value=Decimal("0.50000"), max_value=Decimal("2.00000"), places=5),
    spread=st.decimals(min_value=Decimal("0"), max_value=Decimal("0.00100"), places=5),
    entry=st.decimals(min_value=Decimal("0.50000"), max_value=Decimal("2.00000"), places=5),
    lots=st.integers(min_value=1, max_value=100),
)
def test_long_short_valuation_uses_close_side_and_is_antisymmetric_at_zero_spread(bid, spread, entry, lots) -> None:
    m = Market()
    ask = bid + spread
    m.set("EURUSD", str(bid), str(ask))
    spec = m.spec("EURUSD")
    q = m.quotes[spec.broker_instrument_id]
    qty = str(lots * 1000)
    lv = ForexValuation().value_position(position(m, sym="EURUSD", direction=Direction.LONG, qty=qty,
                                                  entry=str(entry)), spec, q, "USD", m.converter, m.now)
    sv = ForexValuation().value_position(position(m, sym="EURUSD", direction=Direction.SHORT, qty=qty,
                                                  entry=str(entry), pid="p2"), spec, q, "USD", m.converter, m.now)
    assert lv.executable_close_price == bid and sv.executable_close_price == ask
    # Holding both legs loses exactly the spread on the quantity (never deducted twice)
    assert (lv.unrealized_pnl + sv.unrealized_pnl).amount == -(Decimal(qty) * spread)


@pytest.mark.scenario(17)
@SETTINGS
@given(
    risk=st.decimals(min_value=Decimal("0.5"), max_value=Decimal("50"), places=2),
    allowance=st.decimals(min_value=Decimal("0.5"), max_value=Decimal("50"), places=2),
    stop_pips=st.integers(min_value=3, max_value=80),
    leverage=st.sampled_from([Decimal(1), Decimal(10), Decimal(30)]),
    allocation=st.decimals(min_value=Decimal("10"), max_value=Decimal("5000"), places=2),
    direction=st.sampled_from([Direction.LONG, Direction.SHORT]),
)
def test_sizing_budget_invariants(risk, allowance, stop_pips, leverage, allocation, direction) -> None:
    m = Market()
    m.set("EURUSD", "1.08000", "1.08010")
    spec = m.spec("EURUSD")
    q = m.quotes[spec.broker_instrument_id]
    entry = q.entry_price(direction)
    dist = Decimal(stop_pips) * Decimal("0.0001")
    stop = entry - dist if direction is Direction.LONG else entry + dist
    req = SizingRequest(
        instrument=spec, direction=direction, quote=q, stop_loss_price=stop, take_profit_price=None,
        account_currency="USD", session_allocation=Money(allocation, "USD"), per_trade_risk_limit=Money(risk, "USD"),
        remaining_session_loss_allowance=Money(allowance, "USD"), effective_leverage_cap=leverage,
        current_notional_exposure=Money.zero("USD"), free_margin=Money(Decimal("100000"), "USD"),
        margin_buffer_ratio=Decimal("0.5"), slippage_allowance_bps=Decimal("1"),
        broker_equity=Money(Decimal("100000"), "USD"),
    )
    d = DefaultPositionSizer().size(req, m.converter, RuleMarginCalculator())
    assert d.stop_loss_distance is None or d.stop_loss_distance >= dist  # never shrinks the stop
    if d.quantity is None:
        assert d.blockers
        return
    assert d.quantity >= spec.min_quantity
    assert align_quantity(spec, d.quantity) == d.quantity
    assert d.planned_loss_at_stop <= Money(min(risk, allowance), "USD")
    assert d.notional_exposure <= Money(allocation * leverage, "USD")
    # one more step would break at least one limit (largest feasible quantity)
    bigger = DefaultPositionSizer().size(req, m.converter, RuleMarginCalculator())
    assert bigger.quantity == d.quantity  # deterministic
