"""Identifier helpers, including the ownership tags written onto broker orders.

Ownership attribution (spec sections 12-13) relies on every order the bot sends
carrying a deterministic, parseable tag:

* ``client_order_id``: ``U2-<session12>-<seq>-<rand6>``, at most **30** chars
  (seq <= 7 digits). 30 is the strictest venue limit we plan for: IG's
  client-supplied ``dealReference`` (``[A-Za-z0-9_-]{1,30}``), which a future IG
  adapter uses as the per-order ownership/idempotency tag because IG has no
  label field. cTrader allows 50, OANDA ``clientExtensions.id`` 128.
  It is the idempotency key used to reconcile UNKNOWN *entry* outcomes before
  any retry (acceptance test 22). A retry after reconciliation uses a *new*
  seq. It never reaches the broker on a cTrader ``ClosePositionReq`` (see
  ``BrokerAccountSession.close_position``).
* ``label`` (cTrader max 100 chars): ``ultronv2:<session_id>``.

Broker records are keyed by :class:`BrokerRecordKey` = (environment, account_id,
broker_id) because position/order ids can repeat across brokers.
"""

from __future__ import annotations

import re
import secrets
import uuid
from dataclasses import dataclass

from backend.core.enums import BrokerEnvironment, Provider

__all__ = [
    "new_session_id",
    "make_client_order_id",
    "parse_client_order_id",
    "session_label",
    "parse_session_label",
    "BrokerRecordKey",
    "CLIENT_ORDER_ID_MAX_LEN",
    "CLIENT_ORDER_ID_PORTABLE_MAX_LEN",
    "MAX_ORDER_SEQ",
    "LABEL_MAX_LEN",
]

CLIENT_ORDER_ID_MAX_LEN = 50  # cTrader limit
CLIENT_ORDER_ID_PORTABLE_MAX_LEN = 30  # IG dealReference limit; all ids satisfy this
MAX_ORDER_SEQ = 9_999_999  # 7 digits keeps the id within 30 chars
LABEL_MAX_LEN = 100
_LABEL_PREFIX = "ultronv2:"
_COID_RE = re.compile(r"^U2-(?P<session>[0-9a-f]{12})-(?P<seq>\d{1,7})-(?P<rand>[0-9a-z]{6})$")


def new_session_id() -> str:
    """Return a new session id (uuid4 hex, 32 chars)."""
    return uuid.uuid4().hex


def make_client_order_id(session_id: str, seq: int) -> str:
    """Build a unique client order id tagged with the session (first 12 hex chars)."""
    if not 0 <= seq <= MAX_ORDER_SEQ:
        raise ValueError(f"seq must be within [0, {MAX_ORDER_SEQ}]")
    short = session_id.replace("-", "")[:12].lower()
    if len(short) != 12 or not re.fullmatch(r"[0-9a-f]{12}", short):
        raise ValueError("session_id must be a uuid hex string")
    rand = "".join(secrets.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(6))
    coid = f"U2-{short}-{seq}-{rand}"
    if len(coid) > CLIENT_ORDER_ID_PORTABLE_MAX_LEN:  # pragma: no cover - guarded by MAX_ORDER_SEQ
        raise ValueError("client_order_id too long")
    return coid


def parse_client_order_id(value: str | None) -> tuple[str, int] | None:
    """Return ``(session_short_id, seq)`` if ``value`` is an UltronV2 id, else None."""
    if not value:
        return None
    m = _COID_RE.match(value)
    if not m:
        return None
    return m.group("session"), int(m.group("seq"))


def session_label(session_id: str) -> str:
    """Label written to broker orders/positions for ownership attribution."""
    label = f"{_LABEL_PREFIX}{session_id}"
    if len(label) > LABEL_MAX_LEN:
        raise ValueError("label too long")
    return label


def parse_session_label(value: str | None) -> str | None:
    """Return the session id from a label, or None if it is not an UltronV2 label."""
    if value and value.startswith(_LABEL_PREFIX):
        return value[len(_LABEL_PREFIX):] or None
    return None


@dataclass(frozen=True, slots=True)
class BrokerRecordKey:
    """Globally unique key for a broker-side record (position, order, deal)."""

    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    broker_id: str
