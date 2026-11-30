"""Shared builders for the money-domain tests (WP-A)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backend.accounting.forex import ForexValuation
from backend.accounting.ledger import InMemorySessionLedger
from backend.accounting.target_monitor import freeze_target
from backend.brokers.base import DealInfo, PositionInfo, Quote
from backend.brokers.paper.fixtures import paper_instrument_specs
from backend.core.enums import DealStatus, Direction, OrderSide, Ownership, PnLBasis, PositionStatus
from backend.core.money import Money
from backend.risk.currency_conversion import QuoteCurrencyConverter

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
SESSION = "s-test"


class Market:
    """Mutable quote book + converter for tests."""

    def __init__(self, account_id: str = "paper-fx-USD", now: datetime = T0) -> None:
        self.now = now
        self.specs = paper_instrument_specs(account_id)
        self.by_id = {s.broker_instrument_id: s for s in self.specs.values()}
        self.quotes: dict[str, Quote] = {}
        self.converter = QuoteCurrencyConverter(
            pairs={s.broker_instrument_id: (s.base_currency, s.quote_currency) for s in self.specs.values()},
            quote_lookup=self.quotes.get,
            now=lambda: self.now,
            max_age=timedelta(seconds=5),
        )

    def spec(self, sym: str):
        return self.specs[sym]

    def set(self, sym: str, bid: str, ask: str, at: datetime | None = None) -> Quote:
        at = at or self.now
        q = Quote(instrument_id=self.specs[sym].broker_instrument_id, bid=Decimal(bid), ask=Decimal(ask), time=at,
                  received_at=at)
        self.quotes[q.instrument_id] = q
        return q


def make_ledger(market: Market, *, currency: str = "USD", allocation: str = "10", target: str = "100",
                max_loss: str = "10") -> InMemorySessionLedger:
    tgt = freeze_target(
        session_id=SESSION, currency=currency, allocation=Money(Decimal(allocation), currency),
        target_net_profit=Money(Decimal(target), currency), maximum_session_loss=Money(Decimal(max_loss), currency),
        frozen_at=T0,
    )
    return InMemorySessionLedger(target=tgt, instruments=market.by_id, valuation=ForexValuation(),
                                 converter=market.converter, clock=lambda: market.now)


def deal(market: Market, *, deal_id: str, sym: str, direction: Direction, qty: str, price: str, closing: bool,
         pid: str = "p1", commission: str | None = None, pnl: str | None = None, currency: str = "USD",
         ownership: Ownership = Ownership.SESSION_OWNED, session_id: str | None = SESSION,
         status: DealStatus = DealStatus.FILLED, at: datetime | None = None) -> DealInfo:
    spec = market.spec(sym)
    side = (OrderSide.BUY if direction is Direction.LONG else OrderSide.SELL)
    if closing:
        side = OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY
    return DealInfo(
        deal_id=deal_id, order_id=f"o-{deal_id}", position_id=pid, account_id=spec.account_id,
        instrument_id=spec.broker_instrument_id, canonical_symbol=sym, direction=direction, side=side,
        is_closing=closing, status=status, quantity=Decimal(qty), execution_price=Decimal(price),
        executed_at=at or market.now,
        commission=Money(Decimal(commission), currency) if commission is not None else None,
        broker_reported_pnl=Money(Decimal(pnl), currency) if pnl is not None else None,
        pnl_basis=PnLBasis.GROSS if pnl is not None else PnLBasis.UNKNOWN,
        ownership=ownership, session_id=session_id,
    )


def position(market: Market, *, sym: str, direction: Direction, qty: str, entry: str, pid: str = "p1") -> PositionInfo:
    spec = market.spec(sym)
    return PositionInfo(position_id=pid, account_id=spec.account_id, instrument_id=spec.broker_instrument_id,
                        canonical_symbol=sym, direction=direction, quantity=Decimal(qty), entry_price=Decimal(entry),
                        opened_at=market.now, status=PositionStatus.OPEN, ownership=Ownership.SESSION_OWNED,
                        session_id=SESSION)

