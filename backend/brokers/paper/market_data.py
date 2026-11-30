"""Built-in paper connection: simulated accounts with a **labelled synthetic**
quote feed, plus the read-only wrapper and the simulator factory.

* :class:`SyntheticQuoteFeed` - seeded random walk around reference prices
  with typical spreads. Its quotes are **synthetic** (data source label
  ``SYNTHETIC``): they exercise the pipeline end to end and can never establish
  strategy evidence or production readiness. When a session reads a broker
  DEMO/testnet account, that account's real quotes replace them.
* :class:`PaperBrokerAdapter` - the always-present ``paper`` connection
  (provider SIMULATED) listing the built-in simulated accounts.
* :class:`ReadOnlyMarketDataWrapper` - exposes only the read-only members of
  an account handle (S13: the simulator can never reach an order method).
* :class:`PaperSimulatorFactory` - implements ``SimulatorFactory``.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from backend.brokers.base import (
    AccountSnapshot,
    AdapterAvailability,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerAdapter,
    BrokerCapabilities,
    BrokerEventHandler,
    InstrumentSpec,
    ProtectionCapabilities,
    Quote,
    QuoteEvent,
)
from backend.brokers.paper.fixtures import REFERENCE_PRICES, paper_instrument_specs
from backend.brokers.paper.policy import FillPolicy
from backend.brokers.paper.simulator import PaperSimulator
from backend.config.schema import SessionConfig
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    FigureSource,
    MarketType,
    OrderType,
    PnLBasis,
    Provider,
)
from backend.core.errors import BrokerEnvironmentError, CapabilityUnavailableError
from backend.core.money import Money
from backend.data.base import ReadOnlyMarketData
from backend.persistence.ports import simulated_execution_account_id

__all__ = [
    "SYNTHETIC_SOURCE",
    "SyntheticQuoteFeed",
    "PaperMarketAccount",
    "PaperBrokerAdapter",
    "ReadOnlyMarketDataWrapper",
    "PaperSimulatorFactory",
    "PAPER_ACCOUNTS",
]

SYNTHETIC_SOURCE = "SYNTHETIC random walk (labelled; not market data; never evidence)"

#: account_id -> (display name, currency, markets, initial simulated balance)
PAPER_ACCOUNTS: dict[str, tuple[str, str, frozenset[MarketType], Decimal]] = {
    "paper-fx-USD": ("Paper forex (USD)", "USD", frozenset({MarketType.FOREX}), Decimal("10000")),
    "paper-fx-ZAR": ("Paper forex (ZAR)", "ZAR", frozenset({MarketType.FOREX}), Decimal("180000")),
    "paper-crypto-USDT": ("Paper crypto spot (USDT)", "USDT", frozenset({MarketType.CRYPTO_SPOT}), Decimal("10000")),
}

_TYPICAL_SPREAD: dict[str, Decimal] = {
    "EURUSD": Decimal("0.00008"), "GBPUSD": Decimal("0.00012"), "USDJPY": Decimal("0.010"),
    "USDZAR": Decimal("0.00150"), "EURGBP": Decimal("0.00010"), "BTCUSDT": Decimal("0.50"), "ETHUSDT": Decimal("0.05"),
}


class SyntheticQuoteFeed:
    """Seeded random walk. Call :meth:`next_quote` with the current time."""

    def __init__(self, specs: dict[str, InstrumentSpec], seed: int) -> None:
        self._specs = specs
        self._rng = random.Random(seed)
        self._mid = {sym: REFERENCE_PRICES[sym] for sym in specs if sym in REFERENCE_PRICES}

    def next_quote(self, canonical_symbol: str, at: datetime) -> Quote:
        spec = self._specs[canonical_symbol]
        mid = self._mid[canonical_symbol]
        step = mid * Decimal(str(round(self._rng.gauss(0, 1), 6))) * Decimal("0.00004")
        mid = max(mid + step, spec.price_tick * 10)
        self._mid[canonical_symbol] = mid
        half = _TYPICAL_SPREAD.get(canonical_symbol, spec.price_tick * 10) / 2
        bid = (mid - half).quantize(spec.price_tick)
        ask = (mid + half).quantize(spec.price_tick)
        if ask <= bid:
            ask = bid + spec.price_tick
        return Quote(instrument_id=spec.broker_instrument_id, bid=bid, ask=ask, time=at, received_at=at)


class PaperMarketAccount(BrokerAccountSession):
    """A built-in simulated account used for **market data and specs only**
    (execution always goes to the per-session simulator)."""

    def __init__(self, account_id: str, seed: int = 7) -> None:
        name, ccy, markets, balance = PAPER_ACCOUNTS[account_id]
        self._ref = BrokerAccountRef(provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED,
                                     account_id=account_id, display_name=name, supported_markets=markets,
                                     broker_name="UltronV2 simulator", currency=ccy, can_trade=True, selectable=True)
        all_specs = paper_instrument_specs(account_id)
        self._specs = all_specs
        self._balance = balance
        self._feed = SyntheticQuoteFeed(all_specs, seed)
        self._quotes: dict[str, Quote] = {}
        self._subscribed: set[str] = set()
        self._handler: BrokerEventHandler | None = None
        self.data_source = SYNTHETIC_SOURCE

    @property
    def account(self) -> BrokerAccountRef:
        return self._ref

    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self._handler = handler

    async def tick(self, at: datetime) -> list[Quote]:
        """Advance the synthetic feed for every subscribed instrument."""
        out = []
        for sym, spec in self._specs.items():
            if spec.broker_instrument_id in self._subscribed or sym in ("USDZAR", "EURUSD"):
                q = self._feed.next_quote(sym, at)
                self._quotes[q.instrument_id] = q
                out.append(q)
                if self._handler is not None and spec.broker_instrument_id in self._subscribed:
                    await self._handler(QuoteEvent(account_id=self._ref.account_id, quote=q))
        return out

    async def capabilities(self) -> BrokerCapabilities:
        spot = self._ref.supported_markets == frozenset({MarketType.CRYPTO_SPOT})
        return BrokerCapabilities(
            provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED, account_id=self._ref.account_id,
            supported_markets=self._ref.supported_markets, supported_order_types=frozenset({OrderType.MARKET}),
            long_supported=True, short_supported=not spot,
            position_mode=AccountPositionMode.SPOT_WALLET if spot else AccountPositionMode.HEDGING,
            position_specific_close=True,
            protection=ProtectionCapabilities(attached_stop_loss_on_market=True, attached_take_profit_on_market=True,
                                              relative_protection_only_on_market=False, amend_position_protection=True),
            trading_permitted=True, expected_margin_query=True, broker_pnl_basis=PnLBasis.GROSS,
            account_currency=self._ref.currency)

    async def account_snapshot(self) -> AccountSnapshot:
        ccy = self._ref.currency or "USD"
        bal = Money(self._balance, ccy)
        now = max((q.received_at for q in self._quotes.values()), default=None)
        if now is None:
            from datetime import timezone
            now = datetime.now(timezone.utc)
        return AccountSnapshot(provider=Provider.SIMULATED, environment=BrokerEnvironment.SIMULATED,
                               account_id=self._ref.account_id, currency=ccy, cash_balance=bal, equity=bal,
                               margin_used=Money.zero(ccy), free_margin=bal, as_of=now,
                               equity_source=FigureSource.REPORTED, margin_used_source=FigureSource.REPORTED,
                               free_margin_source=FigureSource.REPORTED)

    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        return {s: self._specs[s] for s in canonical_symbols
                if s in self._specs and self._specs[s].market_type in self._ref.supported_markets}

    def all_specs(self) -> dict[str, InstrumentSpec]:
        return dict(self._specs)

    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        self._subscribed.update(instrument_ids)

    async def unsubscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        self._subscribed.difference_update(instrument_ids)

    def last_quote(self, instrument_id: str) -> Quote | None:
        return self._quotes.get(instrument_id)

    async def expected_margin(self, instrument_id, direction, quantities):
        raise CapabilityUnavailableError("market-data account: execution happens on the per-session simulator")

    async def _no_exec(self, *a, **k):
        raise BrokerEnvironmentError("the paper market-data account never executes orders")

    place_order = amend_order = amend_protection = cancel_order = close_position = _no_exec  # type: ignore[assignment]

    async def open_positions(self):
        return ()

    async def pending_orders(self):
        return ()

    async def deals(self, start, end):
        return ()

    async def find_order(self, client_order_id, since):
        return None

    async def reconcile(self, history_since):
        raise BrokerEnvironmentError("the paper market-data account holds no positions")


class PaperBrokerAdapter(BrokerAdapter):
    provider = Provider.SIMULATED
    environment = BrokerEnvironment.SIMULATED

    def __init__(self, seed: int = 7) -> None:
        self._accounts: dict[str, PaperMarketAccount] = {}
        self._handler: BrokerEventHandler | None = None
        self._seed = seed

    def availability(self) -> AdapterAvailability:
        return AdapterAvailability(provider=Provider.SIMULATED, available=True,
                                   reason="built-in simulator (synthetic data unless a broker account feeds quotes)",
                                   eligibility_confirmed=True)

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self._handler = handler
        for a in self._accounts.values():
            a.set_event_handler(handler)

    async def discover_accounts(self) -> Sequence[BrokerAccountRef]:
        return [PaperMarketAccount(aid).account for aid in PAPER_ACCOUNTS]

    async def select_account(self, account_id: str) -> PaperMarketAccount:
        if account_id not in PAPER_ACCOUNTS:
            raise BrokerEnvironmentError(f"unknown paper account {account_id}")
        if account_id not in self._accounts:
            acc = PaperMarketAccount(account_id, seed=self._seed)
            acc.set_event_handler(self._handler)
            self._accounts[account_id] = acc
        return self._accounts[account_id]

    def accounts(self) -> list[PaperMarketAccount]:
        return list(self._accounts.values())


class ReadOnlyMarketDataWrapper:
    """Only the read-only members of an account handle (``ReadOnlyMarketData``)."""

    __slots__ = ("_h",)

    def __init__(self, handle: BrokerAccountSession) -> None:
        self._h = handle

    @property
    def account(self) -> BrokerAccountRef:
        return self._h.account

    async def resolve_instruments(self, canonical_symbols: Sequence[str]) -> dict[str, InstrumentSpec]:
        return await self._h.resolve_instruments(canonical_symbols)

    async def subscribe_quotes(self, instrument_ids: Sequence[str]) -> None:
        await self._h.subscribe_quotes(instrument_ids)

    def last_quote(self, instrument_id: str) -> Quote | None:
        return self._h.last_quote(instrument_id)


class PaperSimulatorFactory:
    """Implements ``services.contracts.SimulatorFactory``."""

    async def create_execution_session(self, *, session_id: str, config: SessionConfig,
                                       market_data: ReadOnlyMarketData | None, fill_policy: FillPolicy,
                                       seed: int) -> PaperSimulator:
        account_id = simulated_execution_account_id(session_id)
        if market_data is not None:
            wanted = tuple(dict.fromkeys(list(config.allowed_instruments) + ["EURUSD", "USDZAR", "USDJPY", "GBPUSD"]))
            specs = await market_data.resolve_instruments(wanted)
        else:
            specs = paper_instrument_specs(account_id)
        balance = PAPER_ACCOUNTS.get(config.account_id or "", (None, None, None, Decimal("10000")))[3]
        return PaperSimulator(account_id=account_id, session_id=session_id, account_currency=config.account_currency,
                              initial_balance=balance, specs=specs, fill_policy=fill_policy, seed=seed)
