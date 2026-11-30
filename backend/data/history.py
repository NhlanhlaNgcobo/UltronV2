"""Append-only quote buffer with point-in-time views (v1.3 sections 4, 8).

* :class:`QuoteHistory` stores quotes per canonical symbol in event-time
  order (out-of-order arrivals are inserted in place; nothing is ever
  overwritten - revised data cannot change what a past view saw because views
  filter by ``as_of``).
* :meth:`QuoteHistory.view` returns a :class:`MarketHistory` that never
  exposes a quote with event time after ``as_of``, nor a bar that had not
  closed by ``as_of``.
* Bars are built from quotes on the requested side; a bucket with no quotes
  is a gap (counted in coverage, never interpolated).
* :class:`QuoteQualityMonitor` flags invalid quotes, outliers and gaps
  (codes ``QUOTE_INVALID``, ``QUOTE_OUTLIER``, ``QUOTE_GAP``,
  ``HISTORY_NOT_WARM`` -> ``NoTradeReason.DATA_QUALITY``).
"""

from __future__ import annotations

import bisect
from collections import defaultdict, deque
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from backend.brokers.base import Quote
from backend.core.gates import GateDecision
from backend.data.base import Bar, HistoryCoverage, PriceSide

__all__ = ["QuoteHistory", "HistoryView", "QuoteQualityMonitor"]


def _price(q: Quote, side: PriceSide) -> Decimal:
    if side is PriceSide.BID:
        return q.bid
    if side is PriceSide.ASK:
        return q.ask
    return q.mid


class QuoteHistory:
    def __init__(self, max_per_symbol: int = 50_000) -> None:
        self._times: dict[str, list[datetime]] = defaultdict(list)
        self._quotes: dict[str, list[Quote]] = defaultdict(list)
        self._max = max_per_symbol

    def append(self, canonical_symbol: str, quote: Quote) -> None:
        times = self._times[canonical_symbol]
        i = bisect.bisect_right(times, quote.time)
        times.insert(i, quote.time)
        self._quotes[canonical_symbol].insert(i, quote)
        if len(times) > self._max:
            del times[0]
            del self._quotes[canonical_symbol][0]

    def view(self, as_of: datetime) -> "HistoryView":
        return HistoryView(self, as_of)

    def _upto(self, sym: str, as_of: datetime) -> list[Quote]:
        times = self._times.get(sym, [])
        j = bisect.bisect_right(times, as_of)
        return self._quotes.get(sym, [])[:j]


class HistoryView:
    """Implements :class:`backend.data.base.MarketHistory`."""

    def __init__(self, store: QuoteHistory, as_of: datetime) -> None:
        self._store = store
        self._as_of = as_of

    @property
    def as_of(self) -> datetime:
        return self._as_of

    def quotes(self, canonical_symbol: str, since: datetime) -> Sequence[Quote]:
        return [q for q in self._store._upto(canonical_symbol, self._as_of) if q.time >= since]

    def bars(self, canonical_symbol: str, resolution: timedelta, count: int, side: PriceSide) -> Sequence[Bar]:
        if count <= 0:
            return []
        secs = int(resolution.total_seconds())
        epoch = self._as_of.timestamp()
        last_end_ts = int(epoch // secs) * secs  # last bucket boundary <= as_of
        first_start_ts = last_end_ts - secs * count
        tzinfo = self._as_of.tzinfo
        start_dt = datetime.fromtimestamp(first_start_ts, tz=tzinfo)
        qs = [q for q in self._store._upto(canonical_symbol, self._as_of) if q.time >= start_dt]
        buckets: dict[int, list[Decimal]] = defaultdict(list)
        for q in qs:
            b = int(q.time.timestamp() // secs) * secs
            if b < last_end_ts:
                buckets[b].append(_price(q, side))
        out: list[Bar] = []
        for b in sorted(buckets):
            px = buckets[b]
            start = datetime.fromtimestamp(b, tz=tzinfo)
            out.append(Bar(canonical_symbol=canonical_symbol, resolution=resolution, start=start,
                           end=start + resolution, side=side, open=px[0], high=max(px), low=min(px), close=px[-1],
                           tick_count=len(px)))
        return out[-count:]

    def coverage(self, canonical_symbol: str, required_lookback: timedelta) -> HistoryCoverage:
        qs = self._store._upto(canonical_symbol, self._as_of)
        if not qs:
            return HistoryCoverage(canonical_symbol=canonical_symbol, earliest=None, latest=None,
                                   required_lookback=required_lookback, warm=False)
        earliest, latest = qs[0].time, qs[-1].time
        gaps = 0
        threshold = max(required_lookback / 20, timedelta(seconds=60))
        window = [q.time for q in qs if q.time >= self._as_of - required_lookback]
        for a, b in zip(window, window[1:]):
            if b - a > threshold:
                gaps += 1
        warm = earliest <= self._as_of - required_lookback and gaps == 0
        return HistoryCoverage(canonical_symbol=canonical_symbol, earliest=earliest, latest=latest,
                               required_lookback=required_lookback, warm=warm, gaps=gaps)


class QuoteQualityMonitor:
    """Per-symbol quote quality gate."""

    def __init__(self, *, max_gap: timedelta = timedelta(seconds=30), outlier_sigma: Decimal = Decimal(12),
                 window: int = 200) -> None:
        self._max_gap = max_gap
        self._sigma = outlier_sigma
        self._last: dict[str, Quote] = {}
        self._moves: dict[str, deque[Decimal]] = defaultdict(lambda: deque(maxlen=window))
        self._flag: dict[str, GateDecision] = {}

    def observe(self, sym: str, q: Quote) -> GateDecision:
        gate = "data_quality"
        prev = self._last.get(sym)
        decision = GateDecision.allow(gate)
        if q.bid <= 0 or q.ask < q.bid:
            decision = GateDecision.block(gate, "QUOTE_INVALID", "invalid quote")
        elif prev is not None:
            move = abs(q.mid - prev.mid) / prev.mid
            moves = self._moves[sym]
            if len(moves) >= 20:
                mean = sum(moves, Decimal(0)) / len(moves)
                if mean > 0 and move > mean * self._sigma and move > Decimal("0.002"):
                    decision = GateDecision.block(gate, "QUOTE_OUTLIER", f"price jump {move:.4%} looks like an outlier")
            moves.append(move)
        if decision.allowed or decision.code != "QUOTE_INVALID":
            self._last[sym] = q
        self._flag[sym] = decision
        return decision

    def gate(self, sym: str, now: datetime) -> GateDecision:
        gate = "data_quality"
        last = self._last.get(sym)
        if last is None:
            return GateDecision.block(gate, "HISTORY_NOT_WARM", "no quotes received yet")
        if now - last.received_at > self._max_gap:
            return GateDecision.block(gate, "QUOTE_GAP", f"no quote for {(now - last.received_at).total_seconds():.0f}s")
        return self._flag.get(sym, GateDecision.allow(gate))
