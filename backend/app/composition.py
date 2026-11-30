"""Process composition: settings, stores, vault, registry (WP-F).

Environment variables (all optional):

* ``ULTRON_DB_URL`` - SQLAlchemy URL (default ``sqlite+pysqlite:///data/ultronv2.sqlite3``)
* ``ULTRON_API_TOKEN`` - local API bearer token (default: generated once into
  ``data/api_token`` with owner-only permissions)
* ``ULTRON_SECRET_KEY`` / ``ULTRON_SECRET_KEYFILE`` - vault encryption key
  (see ``backend/security/secrets.py``)
* ``ULTRON_API_HOST`` / ``ULTRON_API_PORT`` - default 127.0.0.1:8000
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from backend.app.registry import AdapterRegistry
from backend.core.enums import BrokerEnvironment
from backend.persistence.sqlite_store import SqliteStores, make_store_engine
from backend.security.credentials import CredentialVault
from backend.security.secrets import load_secret_box

__all__ = ["Components", "build_components", "load_api_token", "utc_now"]

DATA_DIR = Path(os.environ.get("ULTRON_DATA_DIR", "data"))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def load_api_token() -> str:
    env = os.environ.get("ULTRON_API_TOKEN")
    if env:
        return env
    path = DATA_DIR / "api_token"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, token.encode("ascii"))
    finally:
        os.close(fd)
    return token


@dataclass
class Components:
    stores: SqliteStores
    vault: CredentialVault
    registry: AdapterRegistry
    oauth: object | None


def build_components(db_url: str | None = None) -> Components:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    url = db_url or os.environ.get("ULTRON_DB_URL") or f"sqlite+pysqlite:///{(DATA_DIR / 'ultronv2.sqlite3').as_posix()}"
    engine = make_store_engine(url)
    stores = SqliteStores(engine)
    keyfile = Path(os.environ["ULTRON_SECRET_KEYFILE"]) if os.environ.get("ULTRON_SECRET_KEYFILE") else DATA_DIR / "secret.key"
    box = load_secret_box(keyfile)
    vault = CredentialVault(engine, box)

    binance_factory = ctrader_factory = None
    oauth = None
    try:
        from backend.brokers.binance.adapter import BinanceSpotAdapter

        def binance_factory(env: BrokerEnvironment):  # noqa: F811
            return BinanceSpotAdapter.from_vault(vault, env)
    except ImportError:  # pragma: no cover
        pass
    try:
        from backend.brokers.ctrader.adapter import CTraderAdapter
        from backend.brokers.ctrader.oauth import CTraderOAuth
        from backend.brokers.ctrader.token_store import TokenStore

        tokens = TokenStore(engine, box)
        oauth = CTraderOAuth(vault=vault, tokens=tokens, clock=utc_now)

        def ctrader_factory(env: BrokerEnvironment):  # noqa: F811
            return CTraderAdapter.from_vault(vault, tokens, env, oauth=oauth)
    except ImportError:  # pragma: no cover
        pass
    registry = AdapterRegistry(stores=stores, vault=vault, clock=utc_now, ctrader_factory=ctrader_factory,
                               binance_factory=binance_factory)
    return Components(stores=stores, vault=vault, registry=registry, oauth=oauth)
