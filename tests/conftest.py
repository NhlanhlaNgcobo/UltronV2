"""Shared pytest fixtures. Work packages add fixtures in their own
``tests/<package>/conftest.py``; this file is a frozen contract.

Safety: tests must never open network connections to brokers. The
``_no_network`` autouse fixture blocks, for every non-loopback destination:

* DNS resolution (``socket.getaddrinfo`` / ``gethostbyname`` / ``gethostbyname_ex``),
  so a literal host such as ``demo.ctraderapi.com`` fails before any packet;
* synchronous ``socket.socket.connect`` / ``connect_ex`` / ``sendto``;
* asyncio connects on **both** event-loop families. On Windows the default
  ``ProactorEventLoop`` connects through ``IocpProactor.connect`` ->
  ``_overlapped.ConnectEx`` and never calls ``socket.connect``, so it is
  patched explicitly (plus ``IocpProactor.sendto``); the selector loop's
  ``sock_connect`` is patched too. httpx/anyio async clients go through these.

Blocked calls raise :class:`NetworkBlockedError` (a ``RuntimeError`` subclass,
deliberately *not* ``OSError`` so asyncio's "try the next address" loop cannot
swallow it).

**Explicit sandbox-only integration switch (v1.3 section 10).** A test marked
``@pytest.mark.demo_sandbox`` is *skipped* unless ``ULTRON_DEMO_SANDBOX=1``.
When enabled, only DNS lookups of :data:`DEMO_SANDBOX_HOSTS` (the cTrader
DEMO host and the OAuth token host) succeed, and only connections to the
addresses those lookups returned are allowed. The live host is never in the
allow-list. These observed broker-demo tests are reported separately from
mocked tests and never run in CI.

Revision 3.1: a test additionally marked ``@pytest.mark.demo_sandbox_orders``
(the opt-in DEMO order-lifecycle suite: minimum-volume EURUSD orders on the
DEMO account only, via ``assert_execution_route(BROKER_DEMO, DEMO)``) is
skipped unless **both** ``ULTRON_DEMO_SANDBOX=1`` and
``ULTRON_DEMO_SANDBOX_ORDERS=1`` are set. It never runs by default and is
never claimed unless it was actually run.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from backend.config.schema import ExecutionPolicy, FilterSettings, RiskSettings, ScheduleSettings, SessionConfig
from backend.core.clock import ManualClock
from backend.core.enums import Direction, MarketType, Mode, Provider, TradingStyle


class NetworkBlockedError(RuntimeError):
    """Raised for any non-loopback network access attempted during tests."""


_LOOPBACK_NAMES = frozenset({"localhost", "localhost.", "ip6-localhost"})

#: Hosts reachable only from ``demo_sandbox`` tests with ULTRON_DEMO_SANDBOX=1.
DEMO_SANDBOX_HOSTS: frozenset[str] = frozenset({"demo.ctraderapi.com", "openapi.ctrader.com"})
_sandbox_hosts: set[str] = set()  # active for the current sandbox test only
_sandbox_ips: set[str] = set()  # addresses returned by allowed lookups


def _is_loopback(host: object) -> bool:
    if host is None:
        return True  # getaddrinfo(None, port) resolves to the local wildcard/loopback
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    h = host.strip().lower()
    if h in _LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _host_of(address: Any) -> object:
    if isinstance(address, tuple) and address:
        return address[0]
    return address  # AF_UNIX path etc. is not a network destination


def _check(address: Any, what: str) -> None:
    if isinstance(address, (str, bytes)) and not isinstance(address, tuple):
        # AF_UNIX path (not available on Windows); treat as local.
        return
    host = _host_of(address)
    if isinstance(host, str) and host in _sandbox_ips:
        return
    if not _is_loopback(host):
        raise NetworkBlockedError(f"network access blocked in tests ({what}): {address!r}")


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_sendto = socket.socket.sendto
_real_getaddrinfo = socket.getaddrinfo
_real_gethostbyname = socket.gethostbyname
_real_gethostbyname_ex = socket.gethostbyname_ex


def _guarded_connect(self: socket.socket, address: Any) -> Any:
    _check(address, "socket.connect")
    return _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
    _check(address, "socket.connect_ex")
    return _real_connect_ex(self, address)


def _guarded_sendto(self: socket.socket, data: Any, *args: Any) -> Any:
    address = args[-1] if args else None
    _check(address, "socket.sendto")
    return _real_sendto(self, data, *args)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    if isinstance(host, str) and host.lower().rstrip(".") in _sandbox_hosts:
        result = _real_getaddrinfo(host, *args, **kwargs)
        _sandbox_ips.update(str(info[4][0]) for info in result)
        return result
    if not _is_loopback(host):
        raise NetworkBlockedError(f"DNS resolution blocked in tests: {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


def _guarded_gethostbyname(host: str) -> str:
    if not _is_loopback(host):
        raise NetworkBlockedError(f"DNS resolution blocked in tests: {host!r}")
    return _real_gethostbyname(host)


def _guarded_gethostbyname_ex(host: str) -> Any:
    if not _is_loopback(host):
        raise NetworkBlockedError(f"DNS resolution blocked in tests: {host!r}")
    return _real_gethostbyname_ex(host)


def _patch_asyncio(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio.selector_events as selector_events

    real_sock_connect = selector_events.BaseSelectorEventLoop.sock_connect

    async def guarded_sock_connect(self: Any, sock: socket.socket, address: Any) -> Any:
        _check(address, "selector sock_connect")
        return await real_sock_connect(self, sock, address)

    monkeypatch.setattr(selector_events.BaseSelectorEventLoop, "sock_connect", guarded_sock_connect)

    if sys.platform == "win32":
        import asyncio.windows_events as windows_events

        proactor = windows_events.IocpProactor
        real_proactor_connect = proactor.connect
        real_proactor_sendto = proactor.sendto

        def guarded_proactor_connect(self: Any, conn: Any, address: Any) -> Any:
            _check(address, "IocpProactor.connect")
            return real_proactor_connect(self, conn, address)

        def guarded_proactor_sendto(self: Any, conn: Any, buf: Any, flags: int = 0, addr: Any = None) -> Any:
            _check(addr, "IocpProactor.sendto")
            return real_proactor_sendto(self, conn, buf, flags, addr)

        monkeypatch.setattr(proactor, "connect", guarded_proactor_connect)
        monkeypatch.setattr(proactor, "sendto", guarded_proactor_sendto)


@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    _sandbox_hosts.clear()
    _sandbox_ips.clear()
    if request.node.get_closest_marker("demo_sandbox") is not None:
        if os.environ.get("ULTRON_DEMO_SANDBOX") != "1":
            pytest.skip("broker-demo sandbox switch is off (set ULTRON_DEMO_SANDBOX=1 with demo credentials)")
        if request.node.get_closest_marker("demo_sandbox_orders") is not None and (
            os.environ.get("ULTRON_DEMO_SANDBOX_ORDERS") != "1"
        ):
            pytest.skip("demo order-lifecycle suite is opt-in (also set ULTRON_DEMO_SANDBOX_ORDERS=1)")
        _sandbox_hosts.update(DEMO_SANDBOX_HOSTS)
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", _guarded_sendto)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", _guarded_gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", _guarded_gethostbyname_ex)
    _patch_asyncio(monkeypatch)
    yield
    _sandbox_hosts.clear()
    _sandbox_ips.clear()


@pytest.fixture
def clock() -> ManualClock:
    """Manual clock starting Wednesday 2026-11-25 12:00 UTC (forex market open)."""
    return ManualClock(datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc))


@pytest.fixture
def forex_demo_config() -> SessionConfig:
    """A *complete* forex DEMO config (spec section 17 example plus required settings)."""
    return SessionConfig(
        market_type=MarketType.FOREX,
        trading_style=TradingStyle.SCALPING,
        provider=Provider.CTRADER,
        mode=Mode.BROKER_DEMO,
        connection_id="conn-1",
        account_id="acct-1",
        account_currency="USD",
        initial_budget=Decimal("10.00"),
        target_net_profit=Decimal("100.00"),
        duration_hours=72,
        maximum_session_loss=Decimal("10.00"),
        allowed_instruments=("EURUSD",),
        allowed_directions=(Direction.LONG, Direction.SHORT),
        risk=RiskSettings(max_risk_per_trade=Decimal("1.00"), slippage_allowance_bps=Decimal("1")),
        execution=ExecutionPolicy(max_holding_minutes=15),
        schedule=ScheduleSettings(
            market_timezone="America/New_York",
            entry_window_start="03:00",
            entry_window_end="15:30",
            daily_flatten_time="16:45",
        ),
        filters=FilterSettings(max_spread_pips=Decimal("1.5")),
        strategy_version="eurusd-baseline@1",
    )


@pytest.fixture
def crypto_paper_config() -> SessionConfig:
    """Crypto spot PAPER session on the built-in simulated spot account.
    Deliberately *incomplete* for preflight (no risk/execution/schedule/filters/
    strategy): tests that need a complete crypto config add them; with
    ``allow_overnight_positions=False`` a schedule is required (rev 3.1)."""
    return SessionConfig(
        market_type=MarketType.CRYPTO_SPOT,
        trading_style=TradingStyle.INTRADAY,
        provider=Provider.SIMULATED,
        mode=Mode.PAPER,
        connection_id="paper",
        account_id="paper-crypto-USDT",
        account_currency="USDT",
        initial_budget=Decimal("10.00"),
        target_net_profit=Decimal("100.00"),
        duration_hours=72,
        maximum_session_loss=Decimal("5.00"),
        allowed_instruments=("BTCUSDT",),
        allowed_directions=(Direction.LONG,),
    )
