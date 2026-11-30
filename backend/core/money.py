"""Decimal money, price and quantity primitives.

Rules enforced here (see docs/ARCHITECTURE.md, "Money and Decimal rules"):

* Binary floats are never accepted as money, prices, rates or quantities.
  ``to_decimal`` raises :class:`FloatNotAllowedError` for ``float`` input.
  Adapters that receive protocol doubles (e.g. cTrader absolute prices) must
  convert with :func:`decimal_from_wire_double` at the adapter boundary.
* ``Money`` always carries an ISO-like currency code. Arithmetic between
  different currencies raises :class:`CurrencyMismatchError`; conversion is an
  explicit operation performed by ``backend.risk.currency_conversion``.
* Quantities are expressed in the instrument's *native units* (e.g. base
  currency units for FX, base asset units for crypto spot). Broker wire units
  (cTrader "cents of a unit", lots) are converted inside the adapter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Decimal, InvalidOperation, localcontext
from typing import Union

from backend.core.errors import CurrencyMismatchError, FloatNotAllowedError

__all__ = [
    "DecimalLike",
    "to_decimal",
    "decimal_from_wire_double",
    "decimal_to_wire_double",
    "quantize_down_to_step",
    "round_up_to_step",
    "quantize_to_digits",
    "CurrencyCode",
    "validate_currency",
    "Money",
    "ZERO",
]

DecimalLike = Union[Decimal, int, str]
ZERO = Decimal("0")

_CURRENCY_RE = re.compile(r"^[A-Z0-9]{2,12}$")


def to_decimal(value: DecimalLike) -> Decimal:
    """Convert ``value`` to ``Decimal``; reject floats, bools, NaN and infinities.

    Accepts ``Decimal``, ``int`` and numeric strings (e.g. ``"10.00"``).
    """
    if isinstance(value, bool):
        raise TypeError("bool is not a numeric amount")
    if isinstance(value, float):
        raise FloatNotAllowedError(
            "float values are not allowed for money/prices/quantities; pass a str or Decimal"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a decimal number: {value!r}") from exc
    else:
        raise TypeError(f"unsupported numeric type: {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"non-finite decimal not allowed: {value!r}")
    return result


def decimal_from_wire_double(value: float, digits: int | None = None) -> Decimal:
    """Convert a protocol ``double`` received from a broker into ``Decimal``.

    This is the *only* sanctioned float entry point. ``repr`` gives the shortest
    round-tripping representation, which is then optionally quantised to the
    instrument's price ``digits``. Never perform arithmetic on the float first.
    """
    if not isinstance(value, float):
        raise TypeError("decimal_from_wire_double expects a float from the wire")
    result = Decimal(repr(value))
    if not result.is_finite():
        raise ValueError("non-finite wire double")
    if digits is not None:
        result = quantize_to_digits(result, digits)
    return result


def decimal_to_wire_double(value: Decimal, digits: int) -> float:
    """Quantise a Decimal to ``digits`` and convert it to a float for a protocol
    field that is a ``double`` on the wire. Use only when serialising a request."""
    return float(quantize_to_digits(value, digits))


def quantize_to_digits(value: Decimal, digits: int, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    """Quantise ``value`` to ``digits`` decimal places (``digits`` >= 0)."""
    if digits < 0:
        raise ValueError("digits must be >= 0")
    with localcontext() as ctx:
        ctx.prec = 40
        return value.quantize(Decimal(1).scaleb(-digits), rounding=rounding)


def quantize_down_to_step(value: Decimal, step: Decimal, origin: Decimal = ZERO) -> Decimal:
    """Round ``value`` *down* to ``origin + n*step`` (n >= 0 integer).

    Used for position sizing (spec section 11 step 8: round quantity down to the
    broker's volume increment). Returns ``0`` when ``value`` < ``origin``;
    callers must still check the broker minimum.
    """
    if step <= 0:
        raise ValueError("step must be > 0")
    if value < origin:
        return ZERO
    with localcontext() as ctx:
        ctx.prec = 40
        n = ((value - origin) / step).to_integral_value(rounding=ROUND_DOWN)
        return origin + n * step


def round_up_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round ``value`` *up* to a multiple of ``step`` (conservative cost estimates)."""
    if step <= 0:
        raise ValueError("step must be > 0")
    with localcontext() as ctx:
        ctx.prec = 40
        return (value / step).to_integral_value(rounding=ROUND_UP) * step


CurrencyCode = str


def validate_currency(code: str) -> CurrencyCode:
    """Validate an upper-case currency/asset code (``USD``, ``ZAR``, ``USDT``, ``BTC``)."""
    if not isinstance(code, str) or not _CURRENCY_RE.match(code):
        raise ValueError(f"invalid currency code: {code!r}")
    return code


@dataclass(frozen=True, slots=True)
class Money:
    """An exact amount in a single currency.

    ``Money`` is immutable. ``+``/``-`` require equal currencies; multiplication
    and division are by plain ``Decimal`` scalars only. Display rounding is the
    UI's job; stored amounts keep full precision.
    """

    amount: Decimal
    currency: CurrencyCode

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", to_decimal(self.amount))
        validate_currency(self.currency)

    # constructors -------------------------------------------------------
    @classmethod
    def of(cls, amount: DecimalLike, currency: CurrencyCode) -> "Money":
        return cls(to_decimal(amount), currency)

    @classmethod
    def zero(cls, currency: CurrencyCode) -> "Money":
        return cls(ZERO, currency)

    # arithmetic ---------------------------------------------------------
    def _check(self, other: "Money") -> None:
        if not isinstance(other, Money):
            raise TypeError("Money arithmetic requires Money operands")
        if other.currency != self.currency:
            raise CurrencyMismatchError(f"{self.currency} vs {other.currency}")

    def __add__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount, self.currency)

    def __mul__(self, factor: Decimal | int) -> "Money":
        return Money(self.amount * to_decimal(factor), self.currency)

    __rmul__ = __mul__

    def __truediv__(self, divisor: Decimal | int) -> "Money":
        d = to_decimal(divisor)
        if d == 0:
            raise ZeroDivisionError("Money division by zero")
        return Money(self.amount / d, self.currency)

    # comparisons (same currency only) ------------------------------------
    def __lt__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount < other.amount

    def __le__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount <= other.amount

    def __gt__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount > other.amount

    def __ge__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount >= other.amount

    def is_zero(self) -> bool:
        return self.amount == 0

    def is_negative(self) -> bool:
        return self.amount < 0

    def quantized(self, digits: int) -> "Money":
        """Return a copy rounded half-even to ``digits`` places (for display/reporting)."""
        return Money(quantize_to_digits(self.amount, digits), self.currency)

    def __str__(self) -> str:
        return f"{self.amount} {self.currency}"
