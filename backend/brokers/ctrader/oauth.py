"""cTrader OAuth (research section 2): authorisation URL, immediate code
exchange, single-flight refresh with atomic rotation.

* Credentials (client id, secret, redirect URI) come from the Settings vault
  (``Provider.CTRADER``, DEMO). Nothing secret is logged or returned.
* ``state``: a server-side random nonce (UNVERIFIED that cTrader echoes it;
  if it does not, the single pending nonce still binds the flow and expires
  in 10 minutes).
* Token endpoint method/encoding is a DOC-CONFLICT: POST form-encoded by
  default, configurable. Errors may arrive inside a 200 body (``errorCode``).
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx

from backend.brokers.ctrader.config import AUTH_URL, TOKEN_URL
from backend.brokers.ctrader.token_store import RotationState, TokenRecord, TokenStore
from backend.core.enums import BrokerEnvironment, Provider
from backend.core.errors import LiveTradingDisabledError, ReauthorisationRequiredError
from backend.security.secrets import Secret

__all__ = ["CTraderOAuth", "OAuthError", "CONNECTION_ID"]

CONNECTION_ID = "ctrader-demo"
_INVALID_GRANT = {"ACCESS_DENIED", "INVALID_REQUEST", "INVALID_GRANT", "CH_ACCESS_TOKEN_INVALID"}


class OAuthError(Exception):
    pass


class CTraderOAuth:
    def __init__(self, *, vault, tokens: TokenStore, clock: Callable[[], datetime],
                 transport: httpx.AsyncBaseTransport | None = None, token_method: str = "POST") -> None:
        self._vault = vault
        self.tokens = tokens
        self._clock = clock
        self._transport = transport
        self._method = token_method
        self._pending: dict[str, datetime] = {}
        self._lock = asyncio.Lock()

    def _cred(self, name: str) -> Secret:
        v = self._vault.get(Provider.CTRADER, BrokerEnvironment.DEMO, name)
        if v is None:
            raise OAuthError(f"cTrader {name} is not set; enter it in Settings")
        return v

    def client_id(self) -> Secret:
        return self._cred("client_id")

    def client_secret(self) -> Secret:
        return self._cred("client_secret")

    async def start(self, environment: BrokerEnvironment) -> dict:
        if environment is BrokerEnvironment.LIVE:
            raise LiveTradingDisabledError("cTrader live is disabled in this build")
        now = self._clock()
        self._pending = {k: v for k, v in self._pending.items() if v > now}
        state = secrets.token_urlsafe(24)
        self._pending[state] = now + timedelta(minutes=10)
        q = urlencode({"client_id": self.client_id().reveal(), "redirect_uri": self._cred("redirect_uri").reveal(),
                       "scope": "trading", "product": "web", "state": state})
        return {"provider": "CTRADER", "authorization_url": f"{AUTH_URL}?{q}",
                "expires_at": self._pending[state].isoformat()}

    async def _token_request(self, params: dict[str, str]) -> dict:
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as c:
            if self._method == "GET":
                r = await c.get(TOKEN_URL, params=params)
            else:
                r = await c.post(TOKEN_URL, data=params)
        try:
            data = r.json()
        except ValueError as exc:
            raise OAuthError(f"token endpoint returned HTTP {r.status_code}") from exc
        if r.status_code >= 400 or data.get("errorCode"):
            raise OAuthError(f"token endpoint error: {data.get('errorCode') or r.status_code}")
        if not data.get("accessToken") or not data.get("refreshToken"):
            raise OAuthError("token endpoint returned no tokens")
        return data

    async def complete(self, code: str, state: str) -> TokenRecord:
        now = self._clock()
        if state:
            if self._pending.pop(state, None) is None:
                raise OAuthError("unknown or expired authorisation state")
        elif len(self._pending) != 1:
            raise OAuthError("authorisation state missing")  # UNVERIFIED echo: allow one pending flow only
        else:
            self._pending.clear()
        data = await self._token_request({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self._cred("redirect_uri").reveal(),
            "client_id": self.client_id().reveal(), "client_secret": self.client_secret().reveal()})
        return self.tokens.save_new(CONNECTION_ID, Secret(data["accessToken"]), Secret(data["refreshToken"]),
                                    int(data.get("expiresIn") or 2_628_000), "trading", now)

    async def access_token(self, *, refresh_if_within: timedelta = timedelta(days=3)) -> Secret:
        rec = self.tokens.get(CONNECTION_ID)
        if rec is None:
            raise ReauthorisationRequiredError("cTrader is not connected; click Connect in Settings")
        if rec.rotation_state == RotationState.REAUTH_REQUIRED:
            raise ReauthorisationRequiredError("cTrader authorisation must be renewed")
        if rec.rotation_state == RotationState.REFRESHING or rec.expires_at - self._clock() < refresh_if_within:
            rec = await self.refresh()
        return rec.access_token

    async def refresh(self) -> TokenRecord:
        """Single-flight rotation; never spends a refresh token twice."""
        async with self._lock:
            now = self._clock()
            rec = self.tokens.get(CONNECTION_ID)
            if rec is None:
                raise ReauthorisationRequiredError("cTrader is not connected")
            if rec.rotation_state == RotationState.OK and rec.expires_at - now > timedelta(days=3):
                return rec  # another caller already rotated
            if rec.rotation_state == RotationState.OK and not self.tokens.mark_refreshing(rec, now):
                fresh = self.tokens.get(CONNECTION_ID)
                assert fresh is not None
                return fresh
            rec = self.tokens.get(CONNECTION_ID) or rec
            try:
                data = await self._token_request({
                    "grant_type": "refresh_token", "refresh_token": rec.refresh_token.reveal(),
                    "client_id": self.client_id().reveal(), "client_secret": self.client_secret().reveal()})
            except OAuthError as exc:
                if any(code in str(exc) for code in _INVALID_GRANT):
                    self.tokens.mark_reauth_required(CONNECTION_ID, now)
                    raise ReauthorisationRequiredError("refresh token rejected; reconnect the broker") from exc
                raise  # transport error: stays REFRESHING; retried later with the same stored token
            return self.tokens.commit_rotation(rec, Secret(data["accessToken"]), Secret(data["refreshToken"]),
                                               int(data.get("expiresIn") or 2_628_000), now)
