"""Paper simulator realism contract (frozen; v1.3 section 4, scenario S12).

The simulator (``backend/brokers/paper/``, simulation package) implements the
same :class:`~backend.brokers.base.BrokerAdapter` /
``BrokerAccountSession`` contracts as real venues, so signal, risk, sizing
and accounting logic are shared between simulation and broker modes; only
the execution/data adapters are swapped.

Mandatory realism rules, parameterised by :class:`FillPolicy`:

1. **No look-ahead fills.** An order fills no earlier than the first eligible
   quote/event strictly after ``decision_time + latency``. A signal computed
   from a candle's close never fills at that close.
2. **Executable sides.** Buys fill at ask, sells at bid (plus modelled
   slippage); spread is never deducted separately.
3. **Candle ambiguity.** If stop and target are both crossed inside one bar
   and intrabar order is unknown, apply :class:`CandleAmbiguity` - the stop
   is assumed first, or the sample is rejected. A win is never awarded
   automatically.
4. **Gaps.** A stop is filled at the first executable price *beyond* the stop
   when the market gaps through it (loss can exceed the planned risk).
5. **Liquidity.** A touched limit price does not guarantee a fill; queue and
   liquidity assumptions are explicit (``limit_fill_rule``); partial fills
   are generated when the order exceeds modelled top-of-book size.
6. **Rejects, expiry, closures.** Configurable reject probability, order
   expiry (GTD/IOC/FOK), and no fills while the instrument's schedule is
   closed (orders wait or expire per time-in-force).
7. **Costs.** Commission rules incl. per-fill **minimum commissions**,
   financing at rollover (incl. while EXIT_PENDING), conversion fees.
8. **Reproducibility.** Random draws come from one seeded RNG; the seed, the
   fill-policy hash and the session config hash are persisted in a
   ``RunManifest`` (``backend.persistence.ports``).
9. **Labels.** Every result is labelled with its ``RunKind`` (BACKTEST,
   RESEARCH_SIMULATION, PAPER). Candle-only data is labelled and cannot
   establish production readiness for execution-sensitive scalping.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum

from backend.core.money import to_decimal

__all__ = ["CandleAmbiguity", "LimitFillRule", "FillPolicy"]


class CandleAmbiguity(StrEnum):
    STOP_FIRST = "STOP_FIRST"  # conservative: assume the stop executed first
    REJECT_SAMPLE = "REJECT_SAMPLE"  # drop the sample from evaluation (counted and reported)


class LimitFillRule(StrEnum):
    TRADE_THROUGH = "TRADE_THROUGH"  # limit fills only when price trades strictly through it
    TOUCH_WITH_QUEUE_PROBABILITY = "TOUCH_WITH_QUEUE_PROBABILITY"  # touch fills with probability p


@dataclass(frozen=True, slots=True, kw_only=True)
class FillPolicy:
    policy_id: str
    latency_ms: int
    candle_ambiguity: CandleAmbiguity = CandleAmbiguity.STOP_FIRST
    limit_fill_rule: LimitFillRule = LimitFillRule.TRADE_THROUGH
    touch_fill_probability: Decimal = Decimal("0")
    slippage_bps: Decimal = Decimal("0")
    reject_probability: Decimal = Decimal("0")
    partial_fill_when_exceeds_top_of_book: bool = True
    default_top_of_book_units: Decimal | None = None  # used when quotes carry no size
    fill_on_same_bar_close: bool = False  # must stay False unless the timing model supports it
    liquidity_assumptions: str = "top-of-book only; no depth beyond the quoted size"

    def __post_init__(self) -> None:
        for name in ("touch_fill_probability", "slippage_bps", "reject_probability"):
            object.__setattr__(self, name, to_decimal(getattr(self, name)))
        if self.latency_ms < 0:
            raise ValueError("latency_ms must be >= 0")
        for name in ("touch_fill_probability", "reject_probability"):
            if not (0 <= getattr(self, name) <= 1):
                raise ValueError(f"{name} must be within [0, 1]")
        if self.fill_on_same_bar_close:
            raise ValueError("same-bar-close fills are not supported by the timing model in this build")

    def policy_hash(self) -> str:
        data = {k: str(v) for k, v in asdict(self).items()}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()
