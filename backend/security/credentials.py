"""Encrypted credential vault behind the Settings tab.

* Values are **write-only** from the API: they are encrypted with the
  server-side :class:`SecretBox` (Fernet) and stored in SQLite; reads return
  only metadata and a masked hint (last 4 characters) - never the value.
* Each credential is scoped by ``(provider, environment, name)`` so testnet /
  demo and live keys can never be mixed (scenario S13). Live credentials may
  be stored but no code path in this build can use them for trading
  (``core.safety``).
* Values never appear in logs, audit details, errors or responses.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Column, Engine, LargeBinary, MetaData, String, Table, and_, delete, insert, select

from backend.core.enums import BrokerEnvironment, Provider
from backend.security.secrets import Secret, SecretBox

__all__ = ["CredentialVault", "CredentialMeta", "CREDENTIAL_FIELDS", "CredentialField"]

_META = MetaData()
T_CREDENTIALS = Table(
    "credentials", _META,
    Column("provider", String(16), primary_key=True),
    Column("environment", String(16), primary_key=True),
    Column("name", String(64), primary_key=True),
    Column("ciphertext", LargeBinary, nullable=False),
    Column("hint", String(16), nullable=False),
    Column("updated_at", String(40), nullable=False),
)


@dataclass(frozen=True, slots=True)
class CredentialField:
    name: str
    label: str
    secret: bool  # True = masked input, never echoed
    help: str


#: Everything the Settings tab asks for, per provider.
CREDENTIAL_FIELDS: dict[Provider, tuple[CredentialField, ...]] = {
    Provider.BINANCE: (
        CredentialField("api_key", "API key", True,
                        "Spot Testnet keys come from testnet.binance.vision. Enable reading and spot trading only; "
                        "never enable withdrawals."),
        CredentialField("api_secret", "API secret", True, "Shown once by Binance when the key is created."),
    ),
    Provider.CTRADER: (
        CredentialField("client_id", "Open API client ID", False,
                        "From your approved application at openapi.ctrader.com/apps."),
        CredentialField("client_secret", "Open API client secret", True, "From the same application page."),
        CredentialField("redirect_uri", "Redirect URI", False,
                        "Must exactly match a redirect URI added to the application, e.g. "
                        "http://127.0.0.1:8000/api/oauth/ctrader/callback"),
    ),
}


@dataclass(frozen=True, slots=True)
class CredentialMeta:
    provider: Provider
    environment: BrokerEnvironment
    name: str
    hint: str
    updated_at: datetime


def _hint(value: str, secret: bool) -> str:
    if not secret:
        return value if len(value) <= 16 else value[:13] + "..."
    return ("••••" + value[-4:]) if len(value) >= 8 else "••••"


class CredentialVault:
    def __init__(self, engine: Engine, box: SecretBox) -> None:
        self._engine = engine
        self._box = box
        _META.create_all(engine)

    def _field(self, provider: Provider, name: str) -> CredentialField:
        for f in CREDENTIAL_FIELDS.get(provider, ()):
            if f.name == name:
                return f
        raise KeyError(f"{provider} has no credential named {name!r}")

    def put(self, provider: Provider, environment: BrokerEnvironment, name: str, value: str, now: datetime) -> CredentialMeta:
        if environment is BrokerEnvironment.SIMULATED:
            raise ValueError("simulated accounts need no credentials")
        f = self._field(provider, name)
        value = value.strip()
        if not value:
            raise ValueError("value must not be empty")
        if len(value) > 4096:
            raise ValueError("value too long")
        ct = self._box.encrypt(Secret(value))
        hint = _hint(value, f.secret)
        with self._engine.begin() as conn:
            conn.execute(delete(T_CREDENTIALS).where(and_(
                T_CREDENTIALS.c.provider == str(provider), T_CREDENTIALS.c.environment == str(environment),
                T_CREDENTIALS.c.name == name)))
            conn.execute(insert(T_CREDENTIALS).values(provider=str(provider), environment=str(environment), name=name,
                                                      ciphertext=ct, hint=hint, updated_at=now.isoformat()))
        return CredentialMeta(provider=provider, environment=environment, name=name, hint=hint, updated_at=now)

    def delete(self, provider: Provider, environment: BrokerEnvironment, name: str | None = None) -> int:
        q = delete(T_CREDENTIALS).where(and_(T_CREDENTIALS.c.provider == str(provider),
                                             T_CREDENTIALS.c.environment == str(environment)))
        if name is not None:
            q = q.where(T_CREDENTIALS.c.name == name)
        with self._engine.begin() as conn:
            return conn.execute(q).rowcount or 0

    def list(self) -> list[CredentialMeta]:
        with self._engine.begin() as conn:
            rows = conn.execute(select(T_CREDENTIALS.c.provider, T_CREDENTIALS.c.environment, T_CREDENTIALS.c.name,
                                       T_CREDENTIALS.c.hint, T_CREDENTIALS.c.updated_at)).all()
        return [CredentialMeta(provider=Provider(r[0]), environment=BrokerEnvironment(r[1]), name=r[2], hint=r[3],
                               updated_at=datetime.fromisoformat(r[4])) for r in rows]

    def get(self, provider: Provider, environment: BrokerEnvironment, name: str) -> Secret | None:
        """Server-side use only (adapter construction). Never return to a client."""
        with self._engine.begin() as conn:
            row = conn.execute(select(T_CREDENTIALS.c.ciphertext).where(and_(
                T_CREDENTIALS.c.provider == str(provider), T_CREDENTIALS.c.environment == str(environment),
                T_CREDENTIALS.c.name == name))).first()
        return self._box.decrypt(row[0]) if row else None

    def complete(self, provider: Provider, environment: BrokerEnvironment) -> bool:
        have = {m.name for m in self.list() if m.provider is provider and m.environment is environment}
        return all(f.name in have for f in CREDENTIAL_FIELDS.get(provider, ()))
