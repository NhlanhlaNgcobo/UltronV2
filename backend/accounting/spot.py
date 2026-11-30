"""Crypto spot valuation (original baseline, unchanged by v1.1).

* Long-only and unleveraged: a SHORT position is refused.
* Holdings are valued at the executable **bid** (what selling now would
  realise); fees reduce proceeds/holdings and are booked once as costs.
* Never applied to margined forex (spec section 2).
"""

from __future__ import annotations

from backend.accounting.forex import _BaseValuation
from backend.core.enums import Direction, MarketType

__all__ = ["SpotValuation"]


class SpotValuation(_BaseValuation):
    market_type = MarketType.CRYPTO_SPOT

    def value_position(self, position, instrument, quote, account_currency, converter, as_of):  # type: ignore[override]
        if instrument.market_type is not MarketType.CRYPTO_SPOT:
            raise ValueError("SpotValuation must never be applied to margined forex")
        if position.direction is not Direction.LONG:
            raise ValueError("crypto spot is long-only")
        return super().value_position(position, instrument, quote, account_currency, converter, as_of)

    def realise(self, opening_deals, closing_deal, instrument, account_currency, converter):  # type: ignore[override]
        if instrument.market_type is not MarketType.CRYPTO_SPOT:
            raise ValueError("SpotValuation must never be applied to margined forex")
        if closing_deal.direction is not Direction.LONG:
            raise ValueError("crypto spot is long-only")
        return super().realise(opening_deals, closing_deal, instrument, account_currency, converter)
