"""Risk contracts: currency conversion, margin and position sizing (spec
sections 10-11). Implementations: ``backend/risk/currency_conversion.py``,
``backend/risk/margin.py``, ``backend/risk/sizing.py`` (work package A).

Sizing algorithm contract (spec section 11), implemented by :class:`PositionSizer`:

1. permitted stop distance (respect broker minimum - the GSL minimum when a
   guaranteed stop is required - and never shrink the stop to fit). The
   resulting distance is returned in ``SizingDecision.stop_loss_distance`` and
   is sent as the authoritative ``ProtectionSpec.stop_loss_distance``
2. loss per unit at that stop (+ slippage allowance)
3. convert into the account currency (conservative side)
4. add commissions (incl. minimum commission, both sides) and conversion fees
5. max quantity from per-trade risk allowance
6. cap by remaining session loss allowance (``SessionLedger.remaining_loss_allowance``,
   which already subtracts the planned stop risk of open positions)
7. cap by margin (+buffer), notional exposure and the effective-leverage cap.
   Margin source, in order: ``broker_expected_margin`` (broker-computed, e.g.
   cTrader ``ExpectedMarginReq``; authoritative); else ``MarginCalculator``
   from ``MarginRule`` (flat rate or tiers); else block ``MARGIN_UNKNOWN``.
   Margin is monotonic in quantity, so for a quantity q the sizer uses the
   prefetched margin of the smallest prefetched quantity >= q; quantities
   above the largest prefetched one are capped to it (never extrapolated -
   tiers make margin super-linear). The session layer may size twice:
   prefetch for the min quantity and a few candidates, size, then re-query
   margin for the chosen quantity and re-size.
8. round DOWN to the broker step
9. re-evaluate risk and margin after rounding
10. skip (return blockers, quantity=None) if below broker minimum

v1.3 section 7 additions:

* step 6 uses ``remaining_session_loss_allowance`` which already subtracts
  open-position stop risk **and outstanding order reservations**; the
  execution layer then reserves the sized ``planned_loss_at_stop``
  atomically (``backend.execution.base.RiskReservationBook``);
* step 7 also enforces **account-wide margin headroom**: free margin after
  the entry must stay >= ``min_free_margin_ratio_after_entry`` x broker
  equity (blocker ``ACCOUNT_MARGIN_HEADROOM``), because unrelated positions
  affect liquidation even though their P&L is excluded from the session;
* every conversion rate is time-stamped; a rate older than
  ``max_conversion_rate_age`` (or missing) blocks the entry
  (``CONVERSION_STALE`` / ``CONVERSION_UNAVAILABLE``), never guessed;
* a stale valuation (``SessionEquitySnapshot.stale``) blocks sizing
  (``VALUATION_STALE``).

The sizer never raises allocation, leverage or shrinks stops (spec section 10).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Mapping, Protocol, runtime_checkable

from backend.brokers.base import InstrumentSpec, Quote
from backend.core.enums import Direction
from backend.core.money import Money

__all__ = [
    "ConversionPurpose",
    "ConversionRate",
    "CurrencyConverter",
    "MarginCalculator",
    "SizingBlockerCode",
    "SizingBlocker",
    "SizingRequest",
    "SizingDecision",
    "PositionSizer",
]


class ConversionPurpose(StrEnum):
    """Which side of the market a conversion uses.

    * ``RISK`` - the side that makes a loss/cost *larger* (conservative sizing).
    * ``VALUATION_LONG`` / ``VALUATION_SHORT`` - side consistent with closing a
      long (bid) / short (ask) position, for P&L in account currency.
    * ``DISPLAY`` - mid, only for clearly labelled informational displays;
      never for targets or accounting.
    """

    RISK = "RISK"
    VALUATION_LONG = "VALUATION_LONG"
    VALUATION_SHORT = "VALUATION_SHORT"
    DISPLAY = "DISPLAY"


@dataclass(frozen=True, slots=True, kw_only=True)
class ConversionRate:
    """``1 from_currency = rate to_currency`` with provenance."""

    from_currency: str
    to_currency: str
    rate: Decimal
    purpose: ConversionPurpose
    path: tuple[str, ...]  # instrument ids/symbols used (empty for identity)
    as_of: datetime

    #: local receipt time of the newest quote used (staleness is measured from it)
    received_at: datetime | None = None

    def apply(self, amount: Money) -> Money:
        if amount.currency != self.from_currency:
            raise ValueError(f"rate is for {self.from_currency}, got {amount.currency}")
        return Money(amount.amount * self.rate, self.to_currency)

    def is_stale(self, now: datetime, max_age: timedelta) -> bool:
        """Identity conversions (empty path) are never stale."""
        if not self.path:
            return False
        reference = self.received_at or self.as_of
        return now - reference > max_age


@runtime_checkable
class CurrencyConverter(Protocol):
    """Converts between currencies using live executable quotes (or broker
    conversion chains). Raises ``ConversionUnavailableError`` rather than
    guessing when quotes are missing or older than the converter's configured
    maximum age (``ExecutionPolicy.max_conversion_rate_age_ms``). Every
    returned rate is time-stamped (``as_of`` / ``received_at``)."""

    def rate(self, from_currency: str, to_currency: str, purpose: ConversionPurpose) -> ConversionRate: ...

    def convert(self, amount: Money, to_currency: str, purpose: ConversionPurpose) -> Money: ...


@runtime_checkable
class MarginCalculator(Protocol):
    """Initial margin for a prospective position, in the account currency.
    Returns None when the margin cannot be determined (sizing must block)."""

    def initial_margin(
        self,
        instrument: InstrumentSpec,
        direction: Direction,
        quantity: Decimal,
        price: Decimal,
        account_currency: str,
        converter: CurrencyConverter,
    ) -> Money | None: ...


class SizingBlockerCode(StrEnum):
    BELOW_MINIMUM_VOLUME = "BELOW_MINIMUM_VOLUME"
    RISK_LIMIT = "RISK_LIMIT"
    SESSION_LOSS_ALLOWANCE = "SESSION_LOSS_ALLOWANCE"
    INSUFFICIENT_MARGIN = "INSUFFICIENT_MARGIN"
    MARGIN_BUFFER = "MARGIN_BUFFER"
    MARGIN_UNKNOWN = "MARGIN_UNKNOWN"
    COMMISSION_RESERVE = "COMMISSION_RESERVE"
    STOP_DISTANCE_RULE = "STOP_DISTANCE_RULE"
    LEVERAGE_CAP = "LEVERAGE_CAP"
    NOTIONAL_EXPOSURE_CAP = "NOTIONAL_EXPOSURE_CAP"
    CONVERSION_UNAVAILABLE = "CONVERSION_UNAVAILABLE"
    ABOVE_MAXIMUM_VOLUME = "ABOVE_MAXIMUM_VOLUME"
    INSTRUMENT_NOT_TRADABLE = "INSTRUMENT_NOT_TRADABLE"
    DIRECTION_NOT_ALLOWED = "DIRECTION_NOT_ALLOWED"
    ACCOUNT_MARGIN_HEADROOM = "ACCOUNT_MARGIN_HEADROOM"
    CONVERSION_STALE = "CONVERSION_STALE"
    VALUATION_STALE = "VALUATION_STALE"


@dataclass(frozen=True, slots=True, kw_only=True)
class SizingBlocker:
    code: SizingBlockerCode
    message: str
    details: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class SizingRequest:
    """Inputs for one proposed position. All Money is in ``account_currency``."""

    instrument: InstrumentSpec
    direction: Direction
    quote: Quote
    stop_loss_price: Decimal
    take_profit_price: Decimal | None
    account_currency: str
    session_allocation: Money
    per_trade_risk_limit: Money
    remaining_session_loss_allowance: Money  # from SessionLedger.remaining_loss_allowance (net of open stop risk)
    effective_leverage_cap: Decimal  # from SessionConfig.effective_leverage_cap(); never broker leverage
    current_notional_exposure: Money
    free_margin: Money | None  # broker free margin; None for spot/paper without margin
    margin_buffer_ratio: Decimal
    slippage_allowance_bps: Decimal
    max_notional_exposure: Money | None = None
    #: Broker-computed initial margin keyed by native quantity (see step 7).
    broker_expected_margin: Mapping[Decimal, Money] = field(default_factory=dict)
    guaranteed_stop_required: bool = False  # use GuaranteedStopRule distance + premium
    #: Account-wide headroom (v1.3 section 7). ``broker_equity`` None with a
    #: margined instrument blocks ``ACCOUNT_MARGIN_HEADROOM`` (unknown = unsafe).
    broker_equity: Money | None = None
    min_free_margin_ratio_after_entry: Decimal = Decimal("0.50")
    #: The ledger snapshot used for the allowance was stale -> ``VALUATION_STALE``.
    valuation_stale: bool = False



@dataclass(frozen=True, slots=True, kw_only=True)
class SizingDecision:
    """Result of sizing. ``quantity is None`` means skip the trade and show the
    blockers (spec section 10: "Display the minimum-size or margin blocker")."""

    quantity: Decimal | None
    blockers: tuple[SizingBlocker, ...] = ()
    stop_loss_distance: Decimal | None = None  # authoritative distance used for loss per unit
    planned_loss_at_stop: Money | None = None  # incl. commissions, slippage, conversion
    estimated_round_trip_commission: Money | None = None
    estimated_slippage_cost: Money | None = None
    margin_required: Money | None = None
    notional_exposure: Money | None = None
    effective_leverage: Decimal | None = None
    conversion: tuple[str, ...] = ()  # provenance of rates used
    suggest_demo_mode: bool = False

    @property
    def ok(self) -> bool:
        return self.quantity is not None and not self.blockers


@runtime_checkable
class PositionSizer(Protocol):
    def size(self, request: SizingRequest, converter: CurrencyConverter, margin: MarginCalculator) -> SizingDecision: ...
