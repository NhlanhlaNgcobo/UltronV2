"""SQLite + SQLAlchemy 2 foundation (frozen contract).

Why SQLAlchemy 2 over stdlib sqlite3: typed declarative models shared by
several packages, explicit transactions (``Session.begin()``) for atomic
multi-row writes (token rotation, session state + audit), and a clean path to
another RDBMS later. SQLite specifics are configured here:

* WAL journal (readers do not block the single writer), ``synchronous=FULL``
  (durability over speed for trading records), ``foreign_keys=ON``,
  ``busy_timeout`` so concurrent writers wait instead of failing.
* Decimals are stored as TEXT via :class:`backend.persistence.types.DecimalText`
  (SQLite has no exact decimal type; SQLAlchemy ``Numeric`` would go via float).
* Timestamps are stored as ISO-8601 UTC TEXT via ``UtcDateTime``.

Packages declare their tables on :class:`Base` in their own modules
(``backend/persistence/models.py`` is owned by work package F; the cTrader
token table lives in ``backend/brokers/ctrader/token_store.py``).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

__all__ = ["Base", "make_engine", "make_session_factory", "transaction", "DEFAULT_DB_PATH"]

DEFAULT_DB_PATH = Path("data") / "ultronv2.sqlite3"


class Base(DeclarativeBase):
    """Declarative base for all UltronV2 tables."""


def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=FULL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def make_engine(url: str | None = None, *, echo: bool = False) -> Engine:
    """Create an engine. ``url=None`` -> file DB at :data:`DEFAULT_DB_PATH`.
    Use ``"sqlite+pysqlite:///:memory:"`` in tests (with StaticPool if shared)."""
    if url is None:
        DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite+pysqlite:///{DEFAULT_DB_PATH.as_posix()}"
    engine = create_engine(url, echo=echo, future=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _sqlite_pragmas)
    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@contextmanager
def transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Run a block in one atomic transaction (commit on success, rollback on error)."""
    with factory() as session:
        with session.begin():
            yield session
