"""Trading-cost estimates from broker metadata (spec sections 7, 11, 13).

Commission per fill follows :class:`~backend.brokers.base.CommissionRule`:

* ``PER_MILLION_NOTIONAL`` - ``rate`` per 1,000,000 of notional measured in
  ``rate_currency`` (cTrader's USD-per-million style);
* ``PER_LOT`` - ``rate`` in ``rate_currency`` per lot (``contract_size``);
* ``QUOTE_CCY_PER_LOT`` - ``rate`` in the quote currency per lot;
* ``PERCENTAGE_OF_VALUE`` - ``rate`` is a *fraction* of notional value in the
  quote currency (Binance spot: 0.001 = 0.1%);
* ``NONE`` - zero; ``UNKNOWN`` - raises (sizing must block).

The per-fill ``minimum`` always applies. All estimates convert with
``ConversionPurpose.RISK`` (conservative) and are rounded **up**.
"""

from __future__ import annotations

from decimal import ROUND_UP, Decimal

from backend.brokers.base import InstrumentSpec
from backend.core.enums import CommissionType
from backend.core.errors import CapabilityUnavailableError
from backend.core.money import Money
from backend.risk.base import ConversionPurpose, CurrencyConverter

__all__ = ["commission_per_fill", "round_up_money", "slippage_per_unit"]

_MILLION = Decimal(1_000_000)


def round_up_money(m: Money, digits: int = 8) -> Money:
    return Money(m.amount.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_UP), m.currency)


def commission_per_fill(
    spec: InstrumentSpec,
    quantity: Decimal,
    price: Decimal,
    account_currency: str,
    converter: CurrencyConverter,
) -> Money:
    """Estimated commission for ONE fill of ``quantity`` at ``price``, in the
    account currency, including the per-fill minimum."""
    rule = spec.commission
    ctype = rule.commission_type
    if ctype is CommissionType.UNKNOWN:
        raise CapabilityUnavailableError(f"commission rule unknown for {spec.canonical_symbol}")
    notional_quote = Money(quantity * price, spec.quote_currency)
    if ctype is CommissionType.NONE:
        fee = Money.zero(account_currency)
    elif ctype is CommissionType.PERCENTAGE_OF_VALUE:
        fee = converter.convert(notional_quote * rule.rate, account_currency, ConversionPurpose.RISK)
    elif ctype is CommissionType.QUOTE_CCY_PER_LOT:
        lots = quantity / spec.contract_size
        fee = converter.convert(Money(rule.rate * lots, spec.quote_currency), account_currency, ConversionPurpose.RISK)
    elif ctype is CommissionType.PER_LOT:
        lots = quantity / spec.contract_size
        ccy = rule.rate_currency or spec.quote_currency
        fee = converter.convert(Money(rule.rate * lots, ccy), account_currency, ConversionPurpose.RISK)
    elif ctype is CommissionType.PER_MILLION_NOTIONAL:
        ccy = rule.rate_currency or spec.quote_currency
        notional_in_rate_ccy = converter.convert(notional_quote, ccy, ConversionPurpose.RISK)
        fee = converter.convert(
            Money(notional_in_rate_ccy.amount / _MILLION * rule.rate, ccy), account_currency, ConversionPurpose.RISK
        )
    else:  # pragma: no cover - exhaustive
        raise CapabilityUnavailableError(f"unsupported commission type {ctype}")
    if rule.minimum is not None:
        minimum = converter.convert(rule.minimum, account_currency, ConversionPurpose.RISK)
        if minimum > fee:
            fee = minimum
    return round_up_money(fee)


def slippage_per_unit(price: Decimal, slippage_allowance_bps: Decimal) -> Decimal:
    """Documented slippage allowance per unit per side, in quote currency:
    ``price * bps / 10_000``. Sizing applies it on BOTH the entry and the exit."""
    return price * slippage_allowance_bps / Decimal(10_000)
