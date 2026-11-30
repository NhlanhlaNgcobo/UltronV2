"""Adapter registry and connection catalogue (WP-F composition).

* Exactly one shared :class:`BrokerAdapter` per ``(provider, environment,
  connection_id)``.
* ``execution_session``: PAPER / RESEARCH_SIMULATION always execute on a
  per-session simulator fed by a **read-only** wrapper of the selected
  account (S13); BROKER_DEMO executes on the selected DEMO account handle;
  LIVE raises ``LiveTradingDisabledError``.
* Connection ids: ``paper`` (built-in), ``binance-demo`` / ``binance-live``
  (from Settings keys), ``ctrader-demo`` (after OAuth). Live connections may
  be listed for information but are never selectable for trading.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from backend.brokers.base import AdapterAvailability, BrokerAccountRef, BrokerAccountSession, BrokerAdapter
from backend.brokers.paper.market_data import PaperBrokerAdapter, PaperSimulatorFactory, ReadOnlyMarketDataWrapper
from backend.brokers.paper.policy import FillPolicy
from backend.config.schema import SessionConfig
from backend.core.enums import BrokerEnvironment, MarketType, Mode, Provider
from backend.core.errors import BrokerEnvironmentError, BrokerUnavailableError, LiveTradingDisabledError
from backend.core.safety import assert_environment_permitted
from backend.persistence.sqlite_store import SqliteStores
from backend.security.credentials import CredentialVault

__all__ = ["AdapterRegistry", "ConnectionInfo", "DEFAULT_FILL_POLICY", "connection_id_for"]

DEFAULT_FILL_POLICY = FillPolicy(policy_id="default-v1", latency_ms=250, slippage_bps=__import__("decimal").Decimal("0.2"))


def connection_id_for(provider: Provider, environment: BrokerEnvironment) -> str:
    if provider is Provider.SIMULATED:
        return "paper"
    return f"{provider.value.lower()}-{environment.value.lower()}"


@dataclass(frozen=True)
class ConnectionInfo:
    connection_id: str
    provider: Provider
    environment: BrokerEnvironment
    status: str  # OK, NEEDS_KEYS, REAUTH_REQUIRED, UNAVAILABLE, LIVE_DISABLED
    reason: str
    markets: tuple[MarketType, ...]


class AdapterRegistry:
    def __init__(self, *, stores: SqliteStores, vault: CredentialVault, clock: Callable[[], datetime],
                 ctrader_factory: Callable[[BrokerEnvironment], BrokerAdapter] | None = None,
                 binance_factory: Callable[[BrokerEnvironment], BrokerAdapter] | None = None) -> None:
        self.stores = stores
        self.vault = vault
        self.clock = clock
        self._adapters: dict[tuple[Provider, BrokerEnvironment, str], BrokerAdapter] = {}
        self._paper = PaperBrokerAdapter()
        self._ctrader_factory = ctrader_factory
        self._binance_factory = binance_factory
        self._sim_factory = PaperSimulatorFactory()
        self._handlers: list = []

    # ---------------------------------------------------------- catalogue
    def providers(self) -> list[AdapterAvailability]:
        out = [self._paper.availability()]
        out.append(AdapterAvailability(provider=Provider.BINANCE, available=self._binance_factory is not None,
                                       reason="Binance spot (Spot Testnet for demo). Enter keys in Settings."))
        out.append(AdapterAvailability(provider=Provider.CTRADER, available=self._ctrader_factory is not None,
                                       reason="cTrader Open API (demo only). Enter app credentials in Settings, then connect."))
        out.append(AdapterAvailability(provider=Provider.OANDA, available=False, reason="documented interface only"))
        out.append(AdapterAvailability(provider=Provider.IG, available=False, reason="documented interface only"))
        return out

    def connections(self) -> list[ConnectionInfo]:
        out = [ConnectionInfo("paper", Provider.SIMULATED, BrokerEnvironment.SIMULATED, "OK",
                              "built-in simulator (synthetic data)", (MarketType.FOREX, MarketType.CRYPTO_SPOT))]
        for env in (BrokerEnvironment.DEMO, BrokerEnvironment.LIVE):
            has = self.vault.complete(Provider.BINANCE, env)
            if env is BrokerEnvironment.LIVE:
                status, why = ("LIVE_DISABLED", "live keys stored; live trading is disabled in this build") if has else (
                    "NEEDS_KEYS", "no live keys stored (live trading is disabled in this build)")
            else:
                status, why = ("OK", "Spot Testnet keys stored") if has else ("NEEDS_KEYS", "enter Spot Testnet keys in Settings")
            out.append(ConnectionInfo(connection_id_for(Provider.BINANCE, env), Provider.BINANCE, env, status, why,
                                      (MarketType.CRYPTO_SPOT,)))
        has_app = self.vault.complete(Provider.CTRADER, BrokerEnvironment.DEMO)
        token = self._ctrader_token_status()
        if not has_app:
            status, why = "NEEDS_KEYS", "enter the cTrader Open API application credentials in Settings"
        elif token is None:
            status, why = "NEEDS_KEYS", "credentials stored; click Connect to authorise a demo account"
        else:
            status, why = token
        out.append(ConnectionInfo("ctrader-demo", Provider.CTRADER, BrokerEnvironment.DEMO, status, why,
                                  (MarketType.FOREX,)))
        return out

    def _ctrader_token_status(self) -> tuple[str, str] | None:
        try:
            from backend.brokers.ctrader.token_store import TokenStore
        except Exception:  # noqa: BLE001
            return None
        return TokenStore.status_for(self.stores.engine, "ctrader-demo")

    # ---------------------------------------------------------- adapters
    def _parse(self, connection_id: str) -> tuple[Provider, BrokerEnvironment]:
        if connection_id == "paper":
            return Provider.SIMULATED, BrokerEnvironment.SIMULATED
        prov, _, env = connection_id.partition("-")
        return Provider(prov.upper()), BrokerEnvironment(env.upper())

    async def adapter(self, provider: Provider, environment: BrokerEnvironment, connection_id: str) -> BrokerAdapter:
        if provider is Provider.SIMULATED:
            return self._paper
        if environment is BrokerEnvironment.LIVE:
            raise LiveTradingDisabledError("live connections are disabled in this build")
        assert_environment_permitted(environment)
        key = (provider, environment, connection_id)
        if key in self._adapters:
            return self._adapters[key]
        if provider is Provider.BINANCE and self._binance_factory is not None:
            if not self.vault.complete(Provider.BINANCE, environment):
                raise BrokerUnavailableError("Binance keys are missing; enter them in Settings")
            adapter = self._binance_factory(environment)
        elif provider is Provider.CTRADER and self._ctrader_factory is not None:
            adapter = self._ctrader_factory(environment)
        else:
            raise BrokerUnavailableError(f"{provider} is not available in this build")
        await adapter.connect()
        for h in self._handlers:
            adapter.set_event_handler(h)
        self._adapters[key] = adapter
        return adapter

    def set_event_handler(self, handler) -> None:
        self._handlers = [handler]
        for a in self._adapters.values():
            a.set_event_handler(handler)

    async def adapter_for(self, connection_id: str) -> BrokerAdapter:
        p, e = self._parse(connection_id)
        return await self.adapter(p, e, connection_id)

    async def list_accounts(self, connection_id: str) -> list[BrokerAccountRef]:
        return list(await (await self.adapter_for(connection_id)).discover_accounts())

    async def account_session(self, provider: Provider, environment: BrokerEnvironment, connection_id: str,
                              account_id: str) -> BrokerAccountSession:
        ad = await self.adapter(provider, environment, connection_id)
        return await ad.select_account(account_id)

    async def market_session(self, config: SessionConfig) -> BrokerAccountSession:
        if not config.connection_id or not config.account_id:
            raise BrokerEnvironmentError("no account selected")
        p, e = self._parse(config.connection_id)
        return await self.account_session(p, e, config.connection_id, config.account_id)

    async def execution_session(self, session_id: str, config: SessionConfig,
                                market: BrokerAccountSession | None = None, seed: int = 1) -> BrokerAccountSession:
        if config.mode is Mode.LIVE:
            raise LiveTradingDisabledError("live trading is disabled in this build")
        market = market or await self.market_session(config)
        if config.mode in (Mode.PAPER, Mode.RESEARCH_SIMULATION):
            return await self._sim_factory.create_execution_session(
                session_id=session_id, config=config, market_data=ReadOnlyMarketDataWrapper(market),
                fill_policy=DEFAULT_FILL_POLICY, seed=seed)
        if market.account.environment is not BrokerEnvironment.DEMO:
            raise BrokerEnvironmentError("BROKER_DEMO requires a DEMO account")
        return market

    async def close(self) -> None:
        for a in self._adapters.values():
            try:
                await a.close()
            except Exception:  # noqa: BLE001
                pass
