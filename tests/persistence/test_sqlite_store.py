"""WP-F persistence tests: codec round-trip, lease fencing (S4 support),
atomic reservations under threads (S1 support), write-only credential vault."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.core.enums import BrokerEnvironment, Provider, SessionState
from backend.core.errors import LeaseLostError
from backend.core.money import Money
from backend.core.state import SessionControls
from backend.persistence.codec import dumps, loads
from backend.persistence.ports import SessionRecord
from backend.persistence.sqlite_store import SqliteStores, make_store_engine
from backend.security.credentials import CredentialVault
from backend.security.secrets import SecretBox
from cryptography.fernet import Fernet

T0 = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)


@pytest.fixture
def stores(tmp_path) -> SqliteStores:
    return SqliteStores(make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 'u.db').as_posix()}"))


def _record(cfg) -> SessionRecord:
    return SessionRecord(session_id="s1", config=cfg, state=SessionState.DRAFT, version=1, created_at=T0,
                         controls=SessionControls(started=False, entries_paused=False, stop_requested=None,
                                                  stop_requested_at=None, emergency=False))


def test_codec_round_trip_is_exact(forex_demo_config) -> None:
    rec = _record(forex_demo_config)
    assert loads(SessionRecord, dumps(rec)) == rec


def test_lease_takeover_fences_old_worker(stores: SqliteStores, forex_demo_config) -> None:
    stores.create(_record(forex_demo_config))
    a = stores.acquire("scope", "worker-a", timedelta(seconds=10), T0)
    assert a is not None and stores.acquire("scope", "worker-b", timedelta(seconds=10), T0) is None
    b = stores.acquire("scope", "worker-b", timedelta(seconds=10), T0 + timedelta(seconds=11))  # a expired
    assert b is not None and b.fencing_token == a.fencing_token + 1
    with pytest.raises(LeaseLostError):
        stores.reserve_order_seq("s1", a, T0 + timedelta(seconds=12))
    assert stores.reserve_order_seq("s1", b, T0 + timedelta(seconds=12)) == 0
    assert stores.reserve_order_seq("s1", b, T0 + timedelta(seconds=12)) == 1


def test_parallel_reservations_cannot_overspend(stores: SqliteStores, forex_demo_config) -> None:
    stores.create(_record(forex_demo_config))
    fence = stores.acquire("scope", "w", timedelta(minutes=5), T0)
    results = []

    def go() -> None:
        results.append(stores.try_reserve(
            session_id="s1", canonical_symbol="EURUSD", planned_loss=Money(Decimal("0.60"), "USD"), margin=None,
            notional=Money(Decimal("100"), "USD"), loss_capacity=Money(Decimal("1.00"), "USD"),
            max_open_reservations=5, max_notional=None, fence=fence, now=T0))

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    granted = [r for r in results if hasattr(r, "reservation_id")]
    assert len(granted) == 1
    assert stores.committed("s1", "USD") == Money(Decimal("0.60"), "USD")


def test_credentials_are_write_only_and_scoped(tmp_path) -> None:
    engine = make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 'v.db').as_posix()}")
    vault = CredentialVault(engine, SecretBox(Fernet.generate_key()))
    meta = vault.put(Provider.BINANCE, BrokerEnvironment.DEMO, "api_key", "abcdEFGH12345678wxyz", T0)
    assert meta.hint.endswith("wxyz") and "abcd" not in meta.hint
    assert all("abcdEFGH" not in m.hint for m in vault.list())
    assert vault.get(Provider.BINANCE, BrokerEnvironment.DEMO, "api_key").reveal() == "abcdEFGH12345678wxyz"
    assert vault.get(Provider.BINANCE, BrokerEnvironment.LIVE, "api_key") is None  # never mixed
    assert not vault.complete(Provider.BINANCE, BrokerEnvironment.DEMO)
    vault.put(Provider.BINANCE, BrokerEnvironment.DEMO, "api_secret", "s" * 40, T0)
    assert vault.complete(Provider.BINANCE, BrokerEnvironment.DEMO)
    with pytest.raises(KeyError):
        vault.put(Provider.BINANCE, BrokerEnvironment.DEMO, "withdraw_key", "x" * 10, T0)
    raw = (tmp_path / "v.db").read_bytes()
    assert b"abcdEFGH12345678wxyz" not in raw
