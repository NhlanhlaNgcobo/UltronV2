"""Transparent baseline research hypotheses (v1.3 section 2).

These are **research hypotheses, not profitable strategies**. They emit
signals with ``ProbabilitySource.NONE`` (no calibrated probability exists), so
the evidence gate blocks every operational entry with INSUFFICIENT_EVIDENCE;
only RESEARCH_SIMULATION (simulator only, labelled) may execute them.

* ``eurusd-baseline@1`` - EUR/USD range breakout: the last completed 1-minute
  mid close breaks the high/low of the previous ``range_bars`` bars by more
  than one spread. Stop = 1.5 x the range height (at least 6 pips), take-profit
  = 1.0 x the stop distance, max hold 15 minutes (scalping) / 4 hours
  (intraday variant). Deliberately simple and fixed.
* ``btcusdt-baseline@1`` - the same breakout rule, long-only, for crypto spot.
* ``no-trade-reference@1`` - never trades; the comparison reference under
  identical costs and risk.

Every spec is frozen with a content hash; changing a rule requires a new
version.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backend.brokers.base import CapabilityRequirement, InstrumentSpec, Quote
from backend.core.enums import Direction, MarketType, OrderType, TradingStyle
from backend.core.freshness import DataFreshnessPolicy
from backend.data.base import MarketHistory, PriceSide
from backend.strategies.base import (
    EntrySignal,
    ProbabilitySource,
    ResearchSpec,
    Strategy,
    StrategyKey,
    TimeoutTreatment,
)

__all__ = ["BASELINE_SPECS", "registered_specs", "strategy_for", "spec_for_version", "BreakoutHypothesis",
           "NoTradeReference", "CODE_REVISION"]

CODE_REVISION = "ultronv2-baselines-2026-11-30"
_FROZEN = datetime(2026, 11, 30, tzinfo=timezone.utc)
_FRESH = DataFreshnessPolicy(max_quote_age_ms=2000, max_quote_event_age_ms=3000)


def _spec(spec_id: str, market: MarketType, style: TradingStyle, instruments: tuple[str, ...],
          directions: tuple[Direction, ...], max_hold: timedelta, *, no_trade: bool = False) -> ResearchSpec:
    return ResearchSpec(
        spec_id=spec_id, version="1", title=f"{spec_id} ({style.value.lower()})", market_type=market,
        trading_style=style, instruments=instruments, directions=directions, decision_frequency=timedelta(minutes=1),
        feature_lookbacks={"range": timedelta(minutes=20)},
        entry_predicate=("never" if no_trade else
                         "last 1m mid close breaks the prior 20-bar high (long) / low (short) by more than one spread"),
        entry_order_type=OrderType.MARKET,
        stop_calculation="max(1.5 x 20-bar range height, 6 pips or 0.3% for crypto) from entry",
        take_profit_calculation="1.0 x stop distance",
        max_hold=max_hold, timeout_treatment=TimeoutTreatment.EXIT_AT_MARKET_COUNTS_AS_FAILURE,
        trading_schedule="session schedule (entry window, daily flatten)", cost_model_id="broker-metadata-v1",
        event_policy_id=None, invalidation_conditions=("spread above filter", "stale quotes", "history not warm"),
        success_event="take-profit fills before stop-loss within max_hold under the recorded fill policy",
        data_freshness=_FRESH, code_revision=CODE_REVISION, frozen_at=_FROZEN, net_positive_event=None,
        baseline_spec_id=None, is_no_trade_reference=no_trade, research_hypothesis=True,
        notes="Research hypothesis only; not validated; not a recommendation.",
        # Crypto spot venues place the protective stop as a resting order right
        # after the fill (verified by the engine), not attached to the entry.
        capability_requirements=CapabilityRequirement(market=market, directions=frozenset(directions),
                                                      attached_stop_loss=market is not MarketType.CRYPTO_SPOT),
        requires_event_calendar=False,
    )


BASELINE_SPECS: dict[tuple[str, TradingStyle], ResearchSpec] = {}
for _style, _hold in ((TradingStyle.SCALPING, timedelta(minutes=15)), (TradingStyle.INTRADAY, timedelta(hours=4))):
    BASELINE_SPECS[("eurusd-baseline", _style)] = _spec(
        "eurusd-baseline", MarketType.FOREX, _style, ("EURUSD",), (Direction.LONG, Direction.SHORT), _hold)
    BASELINE_SPECS[("btcusdt-baseline", _style)] = _spec(
        "btcusdt-baseline", MarketType.CRYPTO_SPOT, _style, ("BTCUSDT", "ETHUSDT"), (Direction.LONG,), _hold)
    BASELINE_SPECS[("no-trade-reference", _style)] = _spec(
        "no-trade-reference", MarketType.FOREX, _style, ("EURUSD", "GBPUSD", "USDJPY"),
        (Direction.LONG, Direction.SHORT), _hold, no_trade=True)


def registered_specs() -> list[ResearchSpec]:
    return list(BASELINE_SPECS.values())


def spec_for_version(strategy_version: str, style: TradingStyle) -> ResearchSpec | None:
    spec_id, _, version = strategy_version.partition("@")
    s = BASELINE_SPECS.get((spec_id, style))
    return s if s is not None and s.version == version else None


class BreakoutHypothesis(Strategy):
    def __init__(self, spec: ResearchSpec, key: StrategyKey, range_bars: int = 20) -> None:
        self.spec = spec
        self.key = key
        self.requirements = spec.capability_requirements  # type: ignore[assignment]
        self._n = range_bars
        self._hash = spec.content_hash()

    def evaluate(self, instrument: InstrumentSpec, quote: Quote, history: MarketHistory,
                 now: datetime) -> EntrySignal | None:
        if instrument.canonical_symbol not in self.spec.instruments:
            return None
        bars = history.bars(instrument.canonical_symbol, timedelta(minutes=1), self._n + 1, PriceSide.MID)
        if len(bars) < self._n + 1:
            return None
        prior, last = bars[:-1], bars[-1]
        hi = max(b.high for b in prior)
        lo = min(b.low for b in prior)
        height = hi - lo
        spread = quote.spread
        direction: Direction | None = None
        if last.close > hi + spread:
            direction = Direction.LONG
        elif last.close < lo - spread and Direction.SHORT in self.spec.directions:
            direction = Direction.SHORT
        if direction is None or direction not in self.spec.directions:
            return None
        floor = instrument.pip_size * 6 if instrument.pip_size is not None else quote.mid * Decimal("0.003")
        dist = max(height * Decimal("1.5"), floor)
        entry = quote.entry_price(direction)
        sign = 1 if direction is Direction.LONG else -1
        return EntrySignal(
            key=self.key, research_spec_id=self.spec.spec_id, research_spec_hash=self._hash,
            canonical_symbol=instrument.canonical_symbol, direction=direction,
            probability_source=ProbabilitySource.NONE, calibrated_probability=None, expected_net_value_r=None,
            stop_loss=(entry - sign * dist).quantize(instrument.price_tick),
            take_profit=(entry + sign * dist).quantize(instrument.price_tick),
            max_holding_seconds=int(self.spec.max_hold.total_seconds()), generated_at=now,
            inputs_as_of=min(last.end, now),
            features={"range_high": str(hi), "range_low": str(lo), "last_close": str(last.close)},
        )


class NoTradeReference(BreakoutHypothesis):
    def evaluate(self, instrument, quote, history, now):  # type: ignore[override]
        return None


def strategy_for(spec_id: str, key: StrategyKey) -> Strategy:
    spec = BASELINE_SPECS.get((spec_id, key.trading_style))
    if spec is None:
        raise KeyError(f"unknown research spec {spec_id} for {key.trading_style}")
    if spec.market_type is not key.market_type:
        raise KeyError(f"spec {spec_id} is for {spec.market_type}, not {key.market_type}")
    cls = NoTradeReference if spec.is_no_trade_reference else BreakoutHypothesis
    return cls(spec, key)



