"""Initial-margin estimates from broker margin rules (spec sections 10-11).

Margin is **reserved collateral**, never an expense (acceptance test 7).

* Flat rate: ``margin = notional * initial_margin_rate``.
* Tiers (dynamic leverage): applied progressively - each slice of the
  position (in native base units, up to each tier's ``volume_up_to``) uses
  that tier's rate; quantity beyond the last tier uses the last rate.
* No rule -> ``None`` (sizing blocks ``MARGIN_UNKNOWN`` unless the broker
  supplied an expected-margin figure).

Notional is measured in the base currency (native units) and converted with
the conservative RISK side into the account currency.
"""

from __future__ import annotations

from decimal import Decimal

from backend.brokers.base import InstrumentSpec
from backend.core.enums import Direction
from backend.core.money import ZERO, Money
from backend.risk.base import ConversionPurpose, CurrencyConverter

__all__ = ["RuleMarginCalculator"]


class RuleMarginCalculator:
    """``MarginCalculator`` over ``InstrumentSpec.margin``."""

    def initial_margin(
        self,
        instrument: InstrumentSpec,
        direction: Direction,
        quantity: Decimal,
        price: Decimal,
        account_currency: str,
        converter: CurrencyConverter,
    ) -> Money | None:
        rule = instrument.margin
        if rule is None:
            return None
        if rule.tiers:
            remaining = quantity
            lower = ZERO
            base_margin = ZERO
            last_rate = rule.tiers[-1].margin_rate
            for tier in rule.tiers:
                if remaining <= 0:
                    break
                slice_qty = min(remaining, tier.volume_up_to - lower)
                if slice_qty > 0:
                    base_margin += slice_qty * tier.margin_rate
                    remaining -= slice_qty
                lower = tier.volume_up_to
            if remaining > 0:
                base_margin += remaining * last_rate
        elif rule.initial_margin_rate is not None:
            base_margin = quantity * rule.initial_margin_rate
        else:
            return None
        # Express the base-unit margin in the quote currency at ``price``, then
        # convert quote -> account (RISK side). Conversion errors (missing or
        # stale rates) propagate so sizing blocks instead of guessing.
        in_quote = Money(base_margin * price, instrument.quote_currency)
        return converter.convert(in_quote, account_currency, ConversionPurpose.RISK)
