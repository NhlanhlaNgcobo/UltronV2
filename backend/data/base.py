"""Market-data contracts shared by strategies, filters, the simulator and the
session engine (contract revision 3.1; v1.3 sections 2, 4, 8; spec section 14).

* :class:`Bar` - one completed OHLC bar on a stated price side.
* :class:`MarketHistory` - the **only** way a strategy or filter sees past
  data. Every read is cut off at ``as_of`` (the decision time): quotes whose
  *event time* is later, and bars that have not closed by ``as_of``, are never
  returned (no future data, v1.3 section 8). Revised data never overwrites what
  a past decision saw: an implementation is append-only per symbol.
* :class:`HistoricalDataSource` - optional back-fill (paper: replayed
  fixtures; cTrader: trendbars/ticks requested at ``CommandPriority.RESEARCH``,
  never ahead of protective traffic). Used for warm-up after a restart.
* :class:`ReadOnlyMarketData` - the read-only subset of a broker account
  handle (quotes, instrument specs, history). The paper simulator in PAPER /
  RESEARCH_SIMULATION receives **only** this, never a
  :class:`~backend.brokers.base.BrokerAccountSession`, so a wiring bug cannot
  route an order to the demo account (scenario S13, ARCHITECTURE section 19).

Implementations: WP-C (``backend/data/history.py`` quote/bar buffer with
warm-up status feeding the DATA readiness item), WP-S (paper source), WP-E
(cTrader source). This file is frozen.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

from backend.brokers.base import BrokerAccountRef, InstrumentSpec, Quote
from backend.core.money import to_decimal

__all__ = [
    "PriceSide",
    "Bar",
    "HistoryCoverage",
    "MarketHistory",
    "HistoricalDataSource",
    "ReadOnlyMarketData",
    "assert_not_after",
]


class PriceSide(StrEnum):
    BID = "BID"
    ASK = "ASK"
    MID = "MID"  # labelled; never used for executable valuation


@dataclass(frozen=True, slots=True, kw_only=True)
class Bar:
    canonical_symbol: str
    resolution: timedelta
    start: datetime
    end: datetime  # bar close instant; a bar is visible only once end <= as_of
    side: PriceSide
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    tick_count: int | None = None

    def __post_init__(self) -> None:
        for name in ("open", "high", "low", "close"):
            object.__setattr__(self, name, to_decimal(getattr(self, name)))
        if self.end <= self.start or self.end - self.start != self.resolution:
            raise ValueError("bar end must equal start + resolution")
        if not (self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close)):
            raise ValueError("inconsistent OHLC")


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryCoverage:
    """Warm-up status for one symbol (DATA readiness item)."""

    canonical_symbol: str
    earliest: datetime | None
    latest: datetime | None
    required_lookback: timedelta
    warm: bool  # True when [as_of - required_lookback, as_of] is covered without gaps
    gaps: int = 0


def assert_not_after(timestamps: Sequence[datetime], as_of: datetime) -> None:
    """Reference check for implementations and tests: nothing after ``as_of``."""
    for t in timestamps:
        if t > as_of:
            raise ValueError(f"history item at {t.isoformat()} is after the decision time {as_of.isoformat()}")


@runtime_checkable
class MarketHistory(Protocol):
    """A point-in-time view (``as_of``) of quotes and completed bars."""

    @property
    def as_of(self) -> datetime: ...

    def quotes(self, canonical_symbol: str, since: datetime) -> Sequence[Quote]:
        """Quotes with ``since <= quote.time <= as_of`` in event-time order."""
        ...

    def bars(self, canonical_symbol: str, resolution: timedelta, count: int, side: PriceSide) -> Sequence[Bar]:
        """The last ``count`` completed bars with ``bar.end <= as_of`` (oldest first)."""
        ...

    def coverage(self, canonical_symbol: str, required_lookback: timedelta) -> HistoryCoverage: ...


@runtime_checkable
class HistoricalDataSource(Protocol):
    async def history_bars(
        self, broker_instrument_id: str, resolution: timedelta, start: datetime, end: datetime, side: PriceSide
    ) -> Sequence[Bar]: ...


@runtime_checkable
class ReadOnlyMarketData(Protocol):
    """Read-only market data of the selected account: the same names as the
    matching :class:`~backend.brokers.base.BrokerAccountSession` methods, but
    **no order methods**. The adapter registry (WP-F) hands the simulator a
    wrapper object exposing only these members - never the handle itself."""

    @property
    def account(self) -> BrokerAccountRef: ...

    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]: ...

    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        """Quotes then arrive as ``QuoteEvent`` through the event router."""
        ...

    def last_quote(self, instrument_id: str) -> Quote | None: ...
