"""Bar-replay outcome labelling for research runs (v1.3 section 4; S12).

Given an entry and OHLC bars on the **exit side** (bid bars for longs, ask
bars for shorts), :func:`label_trade` walks bars in time order and decides
whether the take-profit or the stop-loss executed first within ``max_hold``.

* A bar whose range contains both the stop and the target is **ambiguous**
  (intrabar order unknown): ``STOP_FIRST`` assumes the stop executed;
  ``REJECT_SAMPLE`` drops the sample (counted). A win is never awarded
  automatically.
* A bar that opens beyond the stop fills at the open (gap loss beyond plan).
* The entry bar itself is never used for exits (no same-bar-close fills).
* Results are labelled candle-only and cannot establish readiness for
  execution-sensitive scalping.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from backend.brokers.paper.policy import CandleAmbiguity
from backend.core.enums import Direction
from backend.data.base import Bar

__all__ = ["ReplayOutcome", "TradeLabel", "label_trade"]


class ReplayOutcome(StrEnum):
    TAKE_PROFIT = "TAKE_PROFIT"
    STOP_LOSS = "STOP_LOSS"
    TIMEOUT = "TIMEOUT"
    REJECTED_AMBIGUOUS = "REJECTED_AMBIGUOUS"


@dataclass(frozen=True, slots=True)
class TradeLabel:
    outcome: ReplayOutcome
    exit_price: Decimal | None
    exit_at: datetime | None
    ambiguous: bool
    candle_only: bool = True


def label_trade(*, direction: Direction, entry_at: datetime, stop: Decimal, target: Decimal,
                bars: Sequence[Bar], max_hold: timedelta, ambiguity: CandleAmbiguity) -> TradeLabel:
    long = direction is Direction.LONG
    deadline = entry_at + max_hold
    last: Bar | None = None
    for bar in bars:
        if bar.start < entry_at:
            continue  # never exit on the bar that produced the signal or earlier
        if bar.start >= deadline:
            break
        last = bar
        gap_stop = bar.open <= stop if long else bar.open >= stop
        if gap_stop:
            return TradeLabel(outcome=ReplayOutcome.STOP_LOSS, exit_price=bar.open, exit_at=bar.start, ambiguous=False)
        stop_hit = bar.low <= stop if long else bar.high >= stop
        tp_hit = bar.high > target if long else bar.low < target  # trade-through for targets
        if stop_hit and tp_hit:
            if ambiguity is CandleAmbiguity.REJECT_SAMPLE:
                return TradeLabel(outcome=ReplayOutcome.REJECTED_AMBIGUOUS, exit_price=None, exit_at=None, ambiguous=True)
            return TradeLabel(outcome=ReplayOutcome.STOP_LOSS, exit_price=stop, exit_at=bar.end, ambiguous=True)
        if stop_hit:
            return TradeLabel(outcome=ReplayOutcome.STOP_LOSS, exit_price=stop, exit_at=bar.end, ambiguous=False)
        if tp_hit:
            return TradeLabel(outcome=ReplayOutcome.TAKE_PROFIT, exit_price=target, exit_at=bar.end, ambiguous=False)
    return TradeLabel(outcome=ReplayOutcome.TIMEOUT, exit_price=last.close if last else None,
                      exit_at=last.end if last else None, ambiguous=False)
