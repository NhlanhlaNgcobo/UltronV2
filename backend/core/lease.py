"""Execution-owner lease and fencing token (v1.3 section 5).

Exactly one worker may dispatch orders for an **execution account** at a
time. Ownership is a renewable lease on a *scope* string plus a monotonic
**fencing token**:

* ``acquire`` succeeds only if the scope is free, expired at ``now``, or
  already held by the caller. A *new* holder always receives
  ``fencing_token = previous + 1``; a renewal keeps the token.
* Every local order dispatch (outbox claim, ``reserve_order_seq``,
  ``save_state``, risk reservation) passes the :class:`LeaseGrant` and the
  store refuses it with :class:`~backend.core.errors.LeaseLostError` unless
  ``grant.fencing_token`` is the scope's **current** token and the lease is
  unexpired at ``now``. An old worker that resumes after a takeover holds a
  lower token and therefore cannot dispatch (v1.3 scenario S4) - even if its
  own clock thinks the lease is still valid.
* A database lock cannot cancel a request already sent to the broker. On
  every ownership change the new holder reconciles in-flight intents
  (``DISPATCHING``/``UNKNOWN``) before any new entry.

Scope convention: :func:`execution_lease_scope`. In this build at most one
started session may use an execution account at a time (preflight
``ACCOUNT_IN_USE``); a PAPER / RESEARCH_SIMULATION session's execution account
is its own per-session simulated account.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from backend.core.enums import BrokerEnvironment, Provider
from backend.core.errors import LeaseLostError

__all__ = ["LeaseGrant", "execution_lease_scope", "check_grant"]


@dataclass(frozen=True, slots=True, kw_only=True)
class LeaseGrant:
    scope: str
    holder: str  # worker id (process + task)
    fencing_token: int
    acquired_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if self.fencing_token < 1:
            raise ValueError("fencing tokens start at 1")
        if self.expires_at <= self.acquired_at:
            raise ValueError("lease must expire after it is acquired")

    def valid_at(self, now: datetime) -> bool:
        return now < self.expires_at


def execution_lease_scope(provider: Provider, environment: BrokerEnvironment, account_id: str) -> str:
    """Canonical lease scope of an execution account."""
    if not account_id:
        raise ValueError("account_id required")
    return f"exec:{provider}:{environment}:{account_id}"


def check_grant(grant: LeaseGrant, *, current_token: int | None, now: datetime) -> None:
    """Reference fencing check that store implementations must apply
    atomically (inside the same transaction as the guarded write)."""
    if current_token is None or grant.fencing_token != current_token:
        raise LeaseLostError(f"fencing token {grant.fencing_token} is not current ({current_token})")
    if not grant.valid_at(now):
        raise LeaseLostError("lease expired")
