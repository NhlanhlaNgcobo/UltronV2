"""Encrypted OAuth token storage with atomic rotation (research 2.3;
ARCHITECTURE section 13; acceptance test 21).

* One row per connection: encrypted access + refresh token, expiry, scope,
  ``version`` and ``rotation_state`` (OK / REFRESHING / REAUTH_REQUIRED).
* Rotation: mark REFRESHING (committed) -> call the token endpoint ->
  in ONE transaction write the new pair, ``version + 1`` and OK, guarded by
  ``WHERE version = ?`` (two workers can never both spend a refresh token)
  -> only then use the new access token.
* A row found in REFRESHING after a crash is retried once with the stored
  refresh token; an invalid-grant answer moves it to REAUTH_REQUIRED.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import Column, Engine, Integer, LargeBinary, MetaData, String, Table, insert, select, update

from backend.security.secrets import Secret, SecretBox

__all__ = ["TokenStore", "TokenRecord", "RotationState"]

_META = MetaData()
T_TOKENS = Table(
    "ctrader_tokens", _META,
    Column("connection_id", String(64), primary_key=True),
    Column("access_ct", LargeBinary, nullable=False),
    Column("refresh_ct", LargeBinary, nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("scope", String(16), nullable=False),
    Column("version", Integer, nullable=False),
    Column("rotation_state", String(20), nullable=False),
    Column("updated_at", String(40), nullable=False),
)


class RotationState:
    OK = "OK"
    REFRESHING = "REFRESHING"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"


@dataclass(frozen=True)
class TokenRecord:
    connection_id: str
    access_token: Secret
    refresh_token: Secret
    expires_at: datetime
    scope: str
    version: int
    rotation_state: str


class TokenStore:
    def __init__(self, engine: Engine, box: SecretBox) -> None:
        self._engine = engine
        self._box = box
        _META.create_all(engine)

    @staticmethod
    def status_for(engine: Engine, connection_id: str) -> tuple[str, str] | None:
        _META.create_all(engine)
        with engine.connect() as conn:
            row = conn.execute(select(T_TOKENS.c.rotation_state, T_TOKENS.c.scope)
                               .where(T_TOKENS.c.connection_id == connection_id)).first()
        if row is None:
            return None
        if row[0] == RotationState.REAUTH_REQUIRED:
            return "REAUTH_REQUIRED", "reconnect the broker: the authorisation must be renewed"
        scope = "trading" if row[1] == "trading" else "view only"
        return "OK", f"demo account authorised ({scope})"

    def get(self, connection_id: str) -> TokenRecord | None:
        with self._engine.connect() as conn:
            r = conn.execute(select(T_TOKENS).where(T_TOKENS.c.connection_id == connection_id)).mappings().first()
        if r is None:
            return None
        return TokenRecord(connection_id=connection_id, access_token=self._box.decrypt(r["access_ct"]),
                           refresh_token=self._box.decrypt(r["refresh_ct"]),
                           expires_at=datetime.fromisoformat(r["expires_at"]), scope=r["scope"], version=r["version"],
                           rotation_state=r["rotation_state"])

    def save_new(self, connection_id: str, access: Secret, refresh: Secret, expires_in: int, scope: str,
                 now: datetime) -> TokenRecord:
        """First authorisation (or re-consent): replace the row atomically."""
        values = dict(access_ct=self._box.encrypt(access), refresh_ct=self._box.encrypt(refresh),
                      expires_at=(now + timedelta(seconds=expires_in)).isoformat(), scope=scope,
                      rotation_state=RotationState.OK, updated_at=now.isoformat())
        with self._engine.begin() as conn:
            cur = conn.execute(select(T_TOKENS.c.version).where(T_TOKENS.c.connection_id == connection_id)).first()
            if cur is None:
                conn.execute(insert(T_TOKENS).values(connection_id=connection_id, version=1, **values))
            else:
                conn.execute(update(T_TOKENS).where(T_TOKENS.c.connection_id == connection_id)
                             .values(version=cur[0] + 1, **values))
        rec = self.get(connection_id)
        assert rec is not None
        return rec

    def mark_refreshing(self, rec: TokenRecord, now: datetime) -> bool:
        """CAS OK -> REFRESHING; False if another worker got there first."""
        with self._engine.begin() as conn:
            res = conn.execute(update(T_TOKENS).where(
                (T_TOKENS.c.connection_id == rec.connection_id) & (T_TOKENS.c.version == rec.version)
                & (T_TOKENS.c.rotation_state != RotationState.REAUTH_REQUIRED))
                .values(rotation_state=RotationState.REFRESHING, updated_at=now.isoformat()))
            return (res.rowcount or 0) == 1

    def commit_rotation(self, rec: TokenRecord, access: Secret, refresh: Secret, expires_in: int,
                        now: datetime) -> TokenRecord:
        with self._engine.begin() as conn:
            res = conn.execute(update(T_TOKENS).where(
                (T_TOKENS.c.connection_id == rec.connection_id) & (T_TOKENS.c.version == rec.version))
                .values(access_ct=self._box.encrypt(access), refresh_ct=self._box.encrypt(refresh),
                        expires_at=(now + timedelta(seconds=expires_in)).isoformat(), version=rec.version + 1,
                        rotation_state=RotationState.OK, updated_at=now.isoformat()))
            if (res.rowcount or 0) != 1:
                raise RuntimeError("token row changed concurrently; rotation not committed")
        new = self.get(rec.connection_id)
        assert new is not None
        return new

    def mark_reauth_required(self, connection_id: str, now: datetime) -> None:
        with self._engine.begin() as conn:
            conn.execute(update(T_TOKENS).where(T_TOKENS.c.connection_id == connection_id)
                         .values(rotation_state=RotationState.REAUTH_REQUIRED, updated_at=now.isoformat()))


_ = timezone
