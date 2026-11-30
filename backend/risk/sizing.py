"""Position sizing - the 10-step algorithm of spec section 11 (see
``backend/risk/base.py``) with the v1.3 section 7 additions.

Approach: every constraint is monotone in quantity (loss, commission incl.
minimums, margin incl. tiers, notional), so the sizer computes a linear
upper bound, then **binary-searches** the largest broker-step-aligned
quantity that satisfies every constraint exactly (step 9: re-evaluated after
rounding). If even the broker minimum fails, the trade is skipped and every
constraint the minimum violates is reported as a blocker (spec section 10:
"Display the minimum-size or margin blocker", "Offer demo mode").

Never: raise the allocation, raise leverage, shrink the stop, or use the
broker's offered leverage.

Slippage allowance: ``slippage_allowance_bps`` of the entry price, applied
per unit on **both** the entry and the exit (documented, conservative).
"""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal, localcontext

from backend.brokers.base import InstrumentSpec
from backend.core.enums import Direction, MarketType, StopDistanceUnit, TradingAvailability, VolumeStepOrigin
from backend.core.errors import CapabilityUnavailableError, ConversionUnavailableError
from backend.core.money import ZERO, Money, quantize_down_to_step
from backend.risk.base import (
    ConversionPurpose,
    CurrencyConverter,
    MarginCalculator,
    SizingBlocker,
    SizingBlockerCode,
    SizingDecision,
    SizingRequest,
)
from backend.risk.costs import commission_per_fill, round_up_money, slippage_per_unit
from backend.risk.currency_conversion import is_stale_conversion_error

__all__ = ["DefaultPositionSizer", "permitted_stop_distance", "align_quantity"]

_DEMO_HINT_CODES = {
    SizingBlockerCode.BELOW_MINIMUM_VOLUME,
    SizingBlockerCode.INSUFFICIENT_MARGIN,
    SizingBlockerCode.MARGIN_BUFFER,
    SizingBlockerCode.LEVERAGE_CAP,
    SizingBlockerCode.RISK_LIMIT,
    SizingBlockerCode.SESSION_LOSS_ALLOWANCE,
}


def permitted_stop_distance(spec: InstrumentSpec, requested: Decimal, price: Decimal, guaranteed: bool) -> Decimal:
    """Step 1: the stop distance actually used. The requested distance is
    **widened** to the broker minimum (or GSL minimum) when needed - never
    shrunk - and rounded up to the price tick."""
    distance = requested
    rule = spec.stop_distance
    if rule is not None:
        if rule.unit is StopDistanceUnit.PRICE:
            minimum = rule.min_stop_loss_distance
        elif rule.unit is StopDistanceUnit.POINTS:
            minimum = rule.min_stop_loss_distance * spec.price_tick
        else:  # PERCENTAGE of price
            minimum = price * rule.min_stop_loss_distance / Decimal(100)
        if not rule.verified and rule.conservative_min_distance is not None:
            minimum = max(minimum, rule.conservative_min_distance)
        distance = max(distance, minimum)
    if guaranteed and spec.guaranteed_stop is not None:
        distance = max(distance, spec.guaranteed_stop.min_distance)
    tick = spec.price_tick
    with localcontext() as ctx:
        ctx.prec = 40
        return (distance / tick).to_integral_value(rounding=ROUND_UP) * tick


def align_quantity(spec: InstrumentSpec, quantity: Decimal) -> Decimal:
    """Step 8: round DOWN to the broker step. With ``BOTH`` (cTrader step
    origin UNVERIFIED) the result is aligned from 0 and from the minimum."""
    if quantity < spec.min_quantity:
        return ZERO
    step = spec.quantity_step
    if spec.step_origin is VolumeStepOrigin.ZERO:
        return quantize_down_to_step(quantity, step)
    if spec.step_origin is VolumeStepOrigin.MINIMUM:
        return quantize_down_to_step(quantity, step, spec.min_quantity)
    q = quantize_down_to_step(quantity, step, spec.min_quantity)
    while q >= spec.min_quantity and quantize_down_to_step(q, step) != q:
        q -= step
    return q if q >= spec.min_quantity else ZERO


class _Evaluation:
    __slots__ = ("loss", "commission_rt", "slippage", "margin", "notional", "leverage", "failures")

    def __init__(self) -> None:
        self.failures: list[SizingBlocker] = []
        self.loss: Money | None = None
        self.commission_rt: Money | None = None
        self.slippage: Money | None = None
        self.margin: Money | None = None
        self.notional: Money | None = None
        self.leverage: Decimal | None = None


class DefaultPositionSizer:
    """Implements :class:`backend.risk.base.PositionSizer`."""

    def size(self, request: SizingRequest, converter: CurrencyConverter, margin: MarginCalculator) -> SizingDecision:
        spec = request.instrument
        acct = request.account_currency
        pre: list[SizingBlocker] = []
        if request.valuation_stale:
            pre.append(_b(SizingBlockerCode.VALUATION_STALE, "session valuation is stale; entries wait for fresh data"))
        if spec.trading_availability is not TradingAvailability.ENABLED:
            pre.append(_b(SizingBlockerCode.INSTRUMENT_NOT_TRADABLE, f"{spec.canonical_symbol} is {spec.trading_availability}"))
        if request.direction is Direction.SHORT and (
            spec.market_type is MarketType.CRYPTO_SPOT or not spec.short_selling_allowed
        ):
            pre.append(_b(SizingBlockerCode.DIRECTION_NOT_ALLOWED, "short positions are not allowed on this instrument"))
        if pre:
            return SizingDecision(quantity=None, blockers=tuple(pre))

        entry = request.quote.entry_price(request.direction)
        requested = abs(entry - request.stop_loss_price)
        if requested <= 0:
            return SizingDecision(quantity=None, blockers=(
                _b(SizingBlockerCode.STOP_DISTANCE_RULE, "stop must be on the loss side of the entry price"),))
        wrong_side = (
            request.stop_loss_price >= entry if request.direction is Direction.LONG else request.stop_loss_price <= entry
        )
        if wrong_side:
            return SizingDecision(quantity=None, blockers=(
                _b(SizingBlockerCode.STOP_DISTANCE_RULE, "stop is on the wrong side of the entry price"),))
        distance = permitted_stop_distance(spec, requested, entry, request.guaranteed_stop_required)
        slip = slippage_per_unit(entry, request.slippage_allowance_bps)
        loss_per_unit_quote = distance + 2 * slip

        try:
            q_to_acct = converter.rate(spec.quote_currency, acct, ConversionPurpose.RISK)
        except ConversionUnavailableError as exc:
            return SizingDecision(quantity=None, blockers=(_conv_blocker(exc),), stop_loss_distance=distance)
        conv_path = q_to_acct.path

        cap = min(request.per_trade_risk_limit, request.remaining_session_loss_allowance)
        leverage_cap = request.effective_leverage_cap
        notional_limit = request.session_allocation * leverage_cap

        def evaluate(q: Decimal) -> _Evaluation:
            ev = _Evaluation()
            try:
                comm_open = commission_per_fill(spec, q, entry, acct, converter)
                exit_price = entry - distance if request.direction is Direction.LONG else entry + distance
                comm_close = commission_per_fill(spec, q, exit_price, acct, converter)
            except CapabilityUnavailableError as exc:
                ev.failures.append(_b(SizingBlockerCode.COMMISSION_RESERVE, str(exc)))
                return ev
            except ConversionUnavailableError as exc:
                ev.failures.append(_conv_blocker(exc))
                return ev
            price_loss = Money(q * distance * q_to_acct.rate, acct)
            slip_cost = Money(q * 2 * slip * q_to_acct.rate, acct)
            ev.commission_rt = comm_open + comm_close
            ev.slippage = round_up_money(slip_cost)
            ev.loss = round_up_money(price_loss + slip_cost + ev.commission_rt)
            ev.notional = round_up_money(Money(q * entry * q_to_acct.rate, acct))
            with localcontext() as ctx:
                ctx.prec = 40
                ev.leverage = ev.notional.amount / request.session_allocation.amount
            if ev.loss > request.per_trade_risk_limit:
                ev.failures.append(_b(SizingBlockerCode.RISK_LIMIT,
                    f"planned loss {ev.loss} exceeds the per-trade risk limit {request.per_trade_risk_limit}"))
            if ev.loss > request.remaining_session_loss_allowance:
                ev.failures.append(_b(SizingBlockerCode.SESSION_LOSS_ALLOWANCE,
                    f"planned loss {ev.loss} exceeds the remaining session loss allowance "
                    f"{request.remaining_session_loss_allowance}"))
            if ev.notional > notional_limit:
                ev.failures.append(_b(SizingBlockerCode.LEVERAGE_CAP,
                    f"notional {ev.notional} exceeds allocation x leverage cap {leverage_cap} = {notional_limit}",
                    {"effective_leverage": str(ev.leverage), "cap": str(leverage_cap)}))
            if request.max_notional_exposure is not None and (
                request.current_notional_exposure + ev.notional > request.max_notional_exposure
            ):
                ev.failures.append(_b(SizingBlockerCode.NOTIONAL_EXPOSURE_CAP,
                    f"total notional would exceed {request.max_notional_exposure}"))
            if spec.margin is not None or request.broker_expected_margin:
                m = _margin_for(q, request, spec, entry, acct, converter, margin, ev)
                if m is not None:
                    ev.margin = m
                    if request.free_margin is None:
                        ev.failures.append(_b(SizingBlockerCode.INSUFFICIENT_MARGIN, "broker free margin unknown"))
                    elif m > request.free_margin:
                        ev.failures.append(_b(SizingBlockerCode.INSUFFICIENT_MARGIN,
                            f"margin {m} exceeds free margin {request.free_margin}"))
                    elif m * (1 + request.margin_buffer_ratio) > request.free_margin:
                        ev.failures.append(_b(SizingBlockerCode.MARGIN_BUFFER,
                            f"margin {m} plus buffer {request.margin_buffer_ratio} exceeds free margin"))
                    if request.broker_equity is None or request.free_margin is None:
                        ev.failures.append(_b(SizingBlockerCode.ACCOUNT_MARGIN_HEADROOM,
                            "broker equity/free margin unknown: account-wide headroom cannot be checked"))
                    else:
                        after = request.free_margin - m
                        floor = request.broker_equity * request.min_free_margin_ratio_after_entry
                        if after < floor:
                            ev.failures.append(_b(SizingBlockerCode.ACCOUNT_MARGIN_HEADROOM,
                                f"free margin after entry {after} below {request.min_free_margin_ratio_after_entry} "
                                f"x broker equity"))
            return ev

        # Linear upper bound (ignores minimum commissions, which only lower it).
        per_unit_acct = loss_per_unit_quote * q_to_acct.rate
        if per_unit_acct <= 0 or cap.amount <= 0:
            upper = ZERO
        else:
            with localcontext() as ctx:
                ctx.prec = 40
                upper = (cap.amount / per_unit_acct).to_integral_value(rounding=ROUND_DOWN) + spec.quantity_step
                by_notional = notional_limit.amount / (entry * q_to_acct.rate) + spec.quantity_step
            upper = min(upper, by_notional)
        if spec.max_quantity is not None:
            upper = min(upper, spec.max_quantity)
        if request.broker_expected_margin:
            upper = min(upper, max(request.broker_expected_margin))

        best: Decimal | None = None
        best_ev: _Evaluation | None = None
        top = align_quantity(spec, upper)
        if top >= spec.min_quantity:
            step = spec.quantity_step
            lo_n = 0
            hi_n = int(((top - spec.min_quantity) / step).to_integral_value(rounding=ROUND_DOWN))
            # find largest n with feasible(min + n*step), aligned
            while lo_n <= hi_n:
                mid = (lo_n + hi_n) // 2
                q = align_quantity(spec, spec.min_quantity + mid * step)
                if q < spec.min_quantity:
                    hi_n = mid - 1
                    continue
                ev = evaluate(q)
                if not ev.failures:
                    best, best_ev = q, ev
                    lo_n = mid + 1
                else:
                    hi_n = mid - 1

        if best is None or best_ev is None:
            at_min = evaluate(spec.min_quantity)
            blockers = [_b(SizingBlockerCode.BELOW_MINIMUM_VOLUME,
                f"no quantity >= the broker minimum {spec.min_quantity} {spec.base_currency} fits every limit; "
                "the trade is skipped (allocation, leverage and stop are never changed to force a fit)",
                {"min_quantity": str(spec.min_quantity)})]
            blockers.extend(at_min.failures)
            return SizingDecision(
                quantity=None,
                blockers=_dedupe(blockers),
                stop_loss_distance=distance,
                planned_loss_at_stop=at_min.loss,
                estimated_round_trip_commission=at_min.commission_rt,
                estimated_slippage_cost=at_min.slippage,
                margin_required=at_min.margin,
                notional_exposure=at_min.notional,
                effective_leverage=at_min.leverage,
                conversion=conv_path,
                suggest_demo_mode=any(b.code in _DEMO_HINT_CODES for b in blockers),
            )
        return SizingDecision(
            quantity=best,
            stop_loss_distance=distance,
            planned_loss_at_stop=best_ev.loss,
            estimated_round_trip_commission=best_ev.commission_rt,
            estimated_slippage_cost=best_ev.slippage,
            margin_required=best_ev.margin,
            notional_exposure=best_ev.notional,
            effective_leverage=best_ev.leverage,
            conversion=conv_path,
        )


def _margin_for(q, request, spec, entry, acct, converter, margin, ev) -> Money | None:
    if request.broker_expected_margin:
        candidates = sorted(k for k in request.broker_expected_margin if k >= q)
        if not candidates:
            ev.failures.append(_b(SizingBlockerCode.MARGIN_UNKNOWN, "quantity above the largest broker margin quote"))
            return None
        return request.broker_expected_margin[candidates[0]]
    try:
        m = margin.initial_margin(spec, request.direction, q, entry, acct, converter)
    except ConversionUnavailableError as exc:
        ev.failures.append(_conv_blocker(exc))
        return None
    if m is None:
        ev.failures.append(_b(SizingBlockerCode.MARGIN_UNKNOWN, "margin requirement unknown"))
    return m


def _conv_blocker(exc: ConversionUnavailableError) -> SizingBlocker:
    code = SizingBlockerCode.CONVERSION_STALE if is_stale_conversion_error(exc) else SizingBlockerCode.CONVERSION_UNAVAILABLE
    return _b(code, str(exc))


def _b(code: SizingBlockerCode, message: str, details: dict[str, str] | None = None) -> SizingBlocker:
    return SizingBlocker(code=code, message=message, details=details or {})


def _dedupe(blockers: list[SizingBlocker]) -> tuple[SizingBlocker, ...]:
    seen: set[SizingBlockerCode] = set()
    out = []
    for b in blockers:
        if b.code not in seen:
            seen.add(b.code)
            out.append(b)
    return tuple(out)
