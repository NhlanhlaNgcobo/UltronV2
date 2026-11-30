"""Canonical instrument names and display helpers (spec sections 6, 11).

Canonical symbols are UltronV2's own names ("EURUSD", "BTCUSDT"). Broker ids
and broker symbols are resolved **per account** by each adapter's
``resolve_instruments`` and are never shared across accounts or providers.

Lots are a *display* convenience only (``contract_size`` native units per
lot); sizing always works in native units from broker metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from backend.brokers.base import InstrumentSpec
from backend.core.enums import Direction, MarketType

__all__ = [
    "CanonicalInstrument",
    "CANONICAL_INSTRUMENTS",
    "FOREX_RESEARCH_WATCHLIST",
    "canonical",
    "split_symbol",
    "pips_between",
    "lot_equivalent",
    "pip_value_in_quote",
]


@dataclass(frozen=True, slots=True)
class CanonicalInstrument:
    symbol: str
    market_type: MarketType
    base: str
    quote: str
    #: research watchlist only; never auto-enabled (spec section 6)
    watchlist: bool = False


CANONICAL_INSTRUMENTS: dict[str, CanonicalInstrument] = {
    c.symbol: c
    for c in (
        CanonicalInstrument("EURUSD", MarketType.FOREX, "EUR", "USD", watchlist=True),
        CanonicalInstrument("GBPUSD", MarketType.FOREX, "GBP", "USD", watchlist=True),
        CanonicalInstrument("USDJPY", MarketType.FOREX, "USD", "JPY", watchlist=True),
        # Conversion-only pairs (used to convert P&L into ZAR/EUR/GBP accounts);
        # they are not tradable watchlist instruments.
        CanonicalInstrument("USDZAR", MarketType.FOREX, "USD", "ZAR"),
        CanonicalInstrument("EURGBP", MarketType.FOREX, "EUR", "GBP"),
        CanonicalInstrument("BTCUSDT", MarketType.CRYPTO_SPOT, "BTC", "USDT", watchlist=True),
        CanonicalInstrument("ETHUSDT", MarketType.CRYPTO_SPOT, "ETH", "USDT", watchlist=True),
    )
}

#: Spec section 6: research watchlist, starting with EUR/USD. Not a recommendation.
FOREX_RESEARCH_WATCHLIST: tuple[str, ...] = ("EURUSD", "GBPUSD", "USDJPY")


def canonical(symbol: str) -> CanonicalInstrument:
    """Look up a canonical instrument; raises KeyError for unknown names
    (exotics, metals, indices and other CFDs are never added automatically)."""
    return CANONICAL_INSTRUMENTS[symbol.upper().replace("/", "")]


def split_symbol(symbol: str) -> tuple[str, str]:
    c = canonical(symbol)
    return c.base, c.quote


def pips_between(spec: InstrumentSpec, entry: Decimal, close: Decimal, direction: Direction) -> Decimal | None:
    """Signed pips gained (+) or lost (-). Informational only: money is the
    primary result (spec section 16)."""
    if spec.pip_size is None:
        return None
    move = (close - entry) if direction is Direction.LONG else (entry - close)
    return move / spec.pip_size


def lot_equivalent(spec: InstrumentSpec, quantity: Decimal) -> Decimal:
    """Display-only lot equivalent of a native quantity."""
    return quantity / spec.contract_size


def pip_value_in_quote(spec: InstrumentSpec, quantity: Decimal) -> Decimal | None:
    """Value of one pip for ``quantity`` native units, in the quote currency."""
    if spec.pip_size is None:
        return None
    return spec.pip_size * quantity
