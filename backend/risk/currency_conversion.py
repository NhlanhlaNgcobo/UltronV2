"""Currency conversion from live executable quotes (spec sections 11-12;
v1.3 section 7).

:class:`QuoteCurrencyConverter` converts between currencies using the
newest quotes it has been given (direct pair, inverse pair, or one pivot
hop such as EUR->USD->ZAR). Rules:

* identity conversions need no quote and are never stale;
* a missing path raises :class:`ConversionUnavailableError` - rates are never
  guessed;
* a quote older than ``max_age`` (measured from local receipt time) also
  raises ``ConversionUnavailableError`` with ``stale=True`` in the message
  prefix ``CONVERSION_STALE`` so callers can map it to the right blocker;
* sides (``ConversionPurpose``):

  - ``RISK``: the side that makes the converted amount *larger* (conservative
    for losses and costs);
  - ``VALUATION_LONG``: the bid side of a direct pair (closing a long);
  - ``VALUATION_SHORT``: the ask side of a direct pair (closing a short);
  - ``DISPLAY``: mid, for labelled informational displays only.

Every returned :class:`ConversionRate` carries ``as_of`` (quote event time)
and ``received_at`` (local receipt) of the oldest quote on its path.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from backend.brokers.base import Quote
from backend.core.errors import ConversionUnavailableError
from backend.core.money import Money
from backend.risk.base import ConversionPurpose, ConversionRate

__all__ = ["QuoteCurrencyConverter", "CONVERSION_STALE_PREFIX", "is_stale_conversion_error"]

CONVERSION_STALE_PREFIX = "CONVERSION_STALE"
_PIVOTS = ("USD", "EUR", "USDT")


def is_stale_conversion_error(exc: ConversionUnavailableError) -> bool:
    return str(exc).startswith(CONVERSION_STALE_PREFIX)


class QuoteCurrencyConverter:
    """Converter over a set of (base, quote) -> Quote pairs.

    ``pairs`` maps an instrument id to its ``(base_currency, quote_currency)``.
    ``quote_lookup`` returns the latest quote for an instrument id (or None).
    """

    def __init__(
        self,
        *,
        pairs: dict[str, tuple[str, str]],
        quote_lookup: Callable[[str], Quote | None],
        now: Callable[[], datetime],
        max_age: timedelta,
    ) -> None:
        self._pairs = dict(pairs)
        self._lookup = quote_lookup
        self._now = now
        self._max_age = max_age

    # -- public API ---------------------------------------------------------
    def rate(self, from_currency: str, to_currency: str, purpose: ConversionPurpose) -> ConversionRate:
        now = self._now()
        if from_currency == to_currency:
            return ConversionRate(
                from_currency=from_currency, to_currency=to_currency, rate=Decimal(1),
                purpose=purpose, path=(), as_of=now, received_at=now,
            )
        direct = self._leg(from_currency, to_currency, purpose)
        if direct is not None:
            return self._checked(direct, now)
        for pivot in _PIVOTS:
            if pivot in (from_currency, to_currency):
                continue
            a = self._leg(from_currency, pivot, purpose)
            b = self._leg(pivot, to_currency, purpose)
            if a is None or b is None:
                continue
            with localcontext() as ctx:
                ctx.prec = 40
                combined = a.rate * b.rate
            oldest_as_of = min(a.as_of, b.as_of)
            oldest_rx = min(a.received_at or a.as_of, b.received_at or b.as_of)
            return self._checked(
                ConversionRate(
                    from_currency=from_currency, to_currency=to_currency, rate=combined, purpose=purpose,
                    path=a.path + b.path, as_of=oldest_as_of, received_at=oldest_rx,
                ),
                now,
            )
        raise ConversionUnavailableError(f"CONVERSION_UNAVAILABLE: no quote path {from_currency}->{to_currency}")

    def convert(self, amount: Money, to_currency: str, purpose: ConversionPurpose) -> Money:
        if amount.currency == to_currency:
            return amount
        return self.rate(amount.currency, to_currency, purpose).apply(amount)

    def available_pairs(self) -> Iterable[tuple[str, str]]:
        return self._pairs.values()

    # -- internals ---------------------------------------------------------
    def _checked(self, rate: ConversionRate, now: datetime) -> ConversionRate:
        if rate.is_stale(now, self._max_age):
            raise ConversionUnavailableError(
                f"{CONVERSION_STALE_PREFIX}: {rate.from_currency}->{rate.to_currency} via {','.join(rate.path)} "
                f"older than {int(self._max_age.total_seconds() * 1000)} ms"
            )
        return rate

    def _leg(self, from_ccy: str, to_ccy: str, purpose: ConversionPurpose) -> ConversionRate | None:
        for instrument_id, (base, quote_ccy) in self._pairs.items():
            if (base, quote_ccy) == (from_ccy, to_ccy):
                q = self._lookup(instrument_id)
                if q is None:
                    continue
                return ConversionRate(
                    from_currency=from_ccy, to_currency=to_ccy, rate=_direct_side(q, purpose), purpose=purpose,
                    path=(instrument_id,), as_of=q.time, received_at=q.received_at,
                )
            if (base, quote_ccy) == (to_ccy, from_ccy):
                q = self._lookup(instrument_id)
                if q is None:
                    continue
                with localcontext() as ctx:
                    ctx.prec = 40
                    r = Decimal(1) / _inverse_side(q, purpose)
                return ConversionRate(
                    from_currency=from_ccy, to_currency=to_ccy, rate=r, purpose=purpose,
                    path=(instrument_id,), as_of=q.time, received_at=q.received_at,
                )
        return None


def _direct_side(q: Quote, purpose: ConversionPurpose) -> Decimal:
    """1 base = X quote. RISK takes the larger (ask)."""
    if purpose is ConversionPurpose.RISK or purpose is ConversionPurpose.VALUATION_SHORT:
        return q.ask
    if purpose is ConversionPurpose.VALUATION_LONG:
        return q.bid
    return q.mid


def _inverse_side(q: Quote, purpose: ConversionPurpose) -> Decimal:
    """Divisor for 1 quote-ccy = 1/price base. RISK takes the larger result,
    i.e. divides by the smaller price (bid)."""
    if purpose is ConversionPurpose.RISK or purpose is ConversionPurpose.VALUATION_SHORT:
        return q.bid
    if purpose is ConversionPurpose.VALUATION_LONG:
        return q.ask
    return q.mid
