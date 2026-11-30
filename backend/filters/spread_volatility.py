"""Independent spread and volatility entry filters (spec section 14:
scheduled calendars do not cover unexpected news).

* Forex spread is measured in pips (``spread / pip_size``) against
  ``FilterSettings.max_spread_pips``; crypto in basis points of mid.
* A forex session without ``max_spread_pips`` is blocked
  (``SPREAD_FILTER_MISSING``) - fail closed.
* Volatility: ratio of short-window to long-window realised volatility of
  mid-price log-free returns (simple returns); above
  ``max_volatility_ratio`` blocks. Not enough history -> ``HISTORY_NOT_WARM``.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from backend.brokers.base import InstrumentSpec, Quote
from backend.config.schema import FilterSettings
from backend.core.enums import MarketType
from backend.core.gates import GateDecision

__all__ = ["spread_gate", "spread_in_pips", "volatility_gate", "realised_volatility"]


def spread_in_pips(quote: Quote, spec: InstrumentSpec) -> Decimal | None:
    if spec.pip_size is None:
        return None
    return quote.spread / spec.pip_size


def spread_gate(quote: Quote, spec: InstrumentSpec, filters: FilterSettings | None) -> GateDecision:
    gate = "spread"
    if spec.market_type is MarketType.FOREX:
        limit = filters.max_spread_pips if filters else None
        if limit is None:
            return GateDecision.block(gate, "SPREAD_FILTER_MISSING", "no maximum spread configured for forex")
        pips = spread_in_pips(quote, spec)
        if pips is None or pips > limit:
            return GateDecision(gate=gate, allowed=False, code="EXCESSIVE_SPREAD",
                                reason=f"spread {pips} pips exceeds {limit}", details={"spread_pips": str(pips)})
        return GateDecision.allow(gate)
    limit = filters.max_spread_bps if filters else None
    if limit is None:
        return GateDecision.allow(gate)
    bps = quote.spread / quote.mid * Decimal(10_000)
    if bps > limit:
        return GateDecision(gate=gate, allowed=False, code="EXCESSIVE_SPREAD",
                            reason=f"spread {bps:.2f} bps exceeds {limit}", details={"spread_bps": str(bps)})
    return GateDecision.allow(gate)


def realised_volatility(mids: Sequence[Decimal]) -> Decimal | None:
    if len(mids) < 3:
        return None
    rets = [(b - a) / a for a, b in zip(mids, mids[1:]) if a > 0]
    if len(rets) < 2:
        return None
    mean = sum(rets, Decimal(0)) / len(rets)
    var = sum(((r - mean) ** 2 for r in rets), Decimal(0)) / (len(rets) - 1)
    return var.sqrt()


def volatility_gate(
    short_mids: Sequence[Decimal], long_mids: Sequence[Decimal], filters: FilterSettings | None
) -> GateDecision:
    gate = "volatility"
    limit = filters.max_volatility_ratio if filters else None
    if limit is None:
        return GateDecision.allow(gate)
    s, lv = realised_volatility(short_mids), realised_volatility(long_mids)
    if s is None or lv is None:
        return GateDecision.block(gate, "HISTORY_NOT_WARM", "not enough price history for the volatility filter")
    if lv == 0:
        return GateDecision.allow(gate) if s == 0 else GateDecision.block(
            gate, "EXCESSIVE_VOLATILITY", "volatility spike from a flat baseline")
    ratio = s / lv
    if ratio > limit:
        return GateDecision(gate=gate, allowed=False, code="EXCESSIVE_VOLATILITY",
                            reason=f"short/long volatility ratio {ratio:.2f} exceeds {limit}",
                            details={"ratio": str(ratio)})
    return GateDecision.allow(gate)
