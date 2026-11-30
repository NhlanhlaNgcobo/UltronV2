"""Margined-FX valuation (spec section 12; acceptance tests 6-10).

* Unrealised P&L = quantity x (executable close - entry) x direction sign, in
  the quote currency, converted to the account currency with the side that
  matches the close (``VALUATION_LONG`` = bid side for a long,
  ``VALUATION_SHORT`` = ask side for a short).
* Spread is never deducted separately: the close side already contains it.
* Notional is exposure, not cash spent; margin is collateral, not a cost.
* Realised P&L prefers broker-reported figures. A NET broker figure is
  converted back to price-only P&L by adding the closed portion's commission
  and financing, so every cost is booked exactly once through the cost
  entries (never deducted twice).
* Estimated exit cost = closing commission (incl. per-fill minimum), rounded
  up; ``None`` when the commission rule is unknown (snapshot goes stale).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from backend.accounting.base import CostEntry, PositionValuation, RealisedTrade, ValuationModel
from backend.brokers.base import DealInfo, InstrumentSpec, PositionInfo, Quote
from backend.core.enums import CostKind, Direction, MarketType, PnLBasis
from backend.core.errors import CapabilityUnavailableError, ConversionUnavailableError
from backend.core.money import ZERO, Money
from backend.instruments.registry import pips_between
from backend.risk.base import ConversionPurpose, CurrencyConverter
from backend.risk.costs import commission_per_fill

__all__ = ["ForexValuation", "sign", "deal_costs"]


def sign(direction: Direction) -> int:
    return 1 if direction is Direction.LONG else -1


def _valuation_purpose(direction: Direction) -> ConversionPurpose:
    return ConversionPurpose.VALUATION_LONG if direction is Direction.LONG else ConversionPurpose.VALUATION_SHORT


def deal_costs(deal: DealInfo, account_currency: str) -> list[CostEntry]:
    """Costs charged by this deal only (``closed_portion_*`` are never booked)."""
    out: list[CostEntry] = []
    for kind, money in (
        (CostKind.COMMISSION, deal.commission),
        (CostKind.FINANCING, deal.financing),
        (CostKind.CONVERSION, deal.conversion_fee),
    ):
        if money is None or money.amount == 0:
            continue
        if money.currency != account_currency:
            raise ValueError(f"deal {deal.deal_id} {kind} not in the account currency")
        out.append(CostEntry(
            kind=kind, amount=money, occurred_at=deal.executed_at, position_id=deal.position_id,
            source_id=deal.deal_id, included_in_pnl=False,
        ))
    return out


class _BaseValuation(ValuationModel):
    def value_position(
        self,
        position: PositionInfo,
        instrument: InstrumentSpec,
        quote: Quote,
        account_currency: str,
        converter: CurrencyConverter,
        as_of: datetime,
    ) -> PositionValuation:
        close = quote.exit_price(position.direction)
        move = (close - position.entry_price) * sign(position.direction)
        stale_reason: str | None = None
        try:
            pnl = converter.convert(
                Money(position.quantity * move, instrument.quote_currency), account_currency,
                _valuation_purpose(position.direction),
            )
            notional = converter.convert(
                Money(position.quantity * close, instrument.quote_currency), account_currency, ConversionPurpose.RISK
            )
        except ConversionUnavailableError as exc:
            stale_reason = f"CONVERSION_STALE:{instrument.quote_currency}->{account_currency}:{exc}"
            pnl = Money.zero(account_currency)
            notional = Money.zero(account_currency)
        exit_cost: Money | None
        try:
            exit_cost = commission_per_fill(instrument, position.quantity, close, account_currency, converter)
        except (CapabilityUnavailableError, ConversionUnavailableError):
            exit_cost = None
        return PositionValuation(
            position_id=position.position_id,
            canonical_symbol=position.canonical_symbol,
            direction=position.direction,
            quantity=position.quantity,
            entry_price=position.entry_price,
            executable_close_price=close,
            unrealized_pnl=pnl,
            notional_exposure=notional,
            conversion_ref=(instrument.quote_currency, account_currency),
            as_of=as_of,
            pips=pips_between(instrument, position.entry_price, close, position.direction),
            quote_time=quote.time,
            quote_received_at=quote.received_at,
            stale=stale_reason is not None,
            stale_reason=stale_reason,
            estimated_exit_cost=exit_cost,
        )

    def realise(
        self,
        opening_deals: Sequence[DealInfo],
        closing_deal: DealInfo,
        instrument: InstrumentSpec,
        account_currency: str,
        converter: CurrencyConverter,
    ) -> RealisedTrade:
        if not opening_deals:
            raise ValueError(f"no opening deals for position {closing_deal.position_id}")
        qty_open = sum((d.quantity for d in opening_deals), ZERO)
        vwap = sum((d.quantity * d.execution_price for d in opening_deals), ZERO) / qty_open
        qty = closing_deal.quantity
        direction = closing_deal.direction
        confirmed = closing_deal.broker_reported_pnl is not None
        if confirmed and closing_deal.pnl_basis is PnLBasis.GROSS:
            gross = closing_deal.broker_reported_pnl
        elif confirmed and closing_deal.pnl_basis is PnLBasis.NET:
            gross = closing_deal.broker_reported_pnl
            for extra in (closing_deal.closed_portion_commission, closing_deal.closed_portion_financing):
                if extra is not None:
                    gross = gross + extra  # back out costs already inside the NET figure
        else:
            confirmed = False
            move_quote = Money(qty * (closing_deal.execution_price - vwap) * sign(direction), instrument.quote_currency)
            if closing_deal.quote_to_account_rate is not None:
                gross = Money(move_quote.amount * closing_deal.quote_to_account_rate, account_currency)
            else:
                gross = converter.convert(move_quote, account_currency, _valuation_purpose(direction))
        if gross.currency != account_currency:
            raise ValueError("realised P&L must be in the account currency")
        costs = tuple(self.costs_from_deal(closing_deal, account_currency))
        net = gross - sum((c.amount for c in costs if not c.included_in_pnl), Money.zero(account_currency))
        return RealisedTrade(
            position_id=closing_deal.position_id or "",
            canonical_symbol=closing_deal.canonical_symbol,
            direction=direction,
            quantity=qty,
            entry_price=vwap,
            exit_price=closing_deal.execution_price,
            opened_at=min(d.executed_at for d in opening_deals),
            closed_at=closing_deal.executed_at,
            gross_pnl=gross,
            costs=costs,
            net_pnl=net,
            confirmed_by_broker=confirmed,
        )

    def costs_from_deal(self, deal: DealInfo, account_currency: str) -> Sequence[CostEntry]:
        return deal_costs(deal, account_currency)


class ForexValuation(_BaseValuation):
    market_type = MarketType.FOREX

    def value_position(self, position, instrument, quote, account_currency, converter, as_of):  # type: ignore[override]
        if instrument.market_type is not MarketType.FOREX:
            raise ValueError("ForexValuation is only for FOREX instruments")
        return super().value_position(position, instrument, quote, account_currency, converter, as_of)

    def realise(self, opening_deals, closing_deal, instrument, account_currency, converter):  # type: ignore[override]
        if instrument.market_type is not MarketType.FOREX:
            raise ValueError("ForexValuation is only for FOREX instruments")
        return super().realise(opening_deals, closing_deal, instrument, account_currency, converter)
