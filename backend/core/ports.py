"""Cross-cutting ports (interfaces) for audit logging and notifications.

Implementations live in ``backend/audit`` and ``backend/notifications`` (owned
by the API/persistence package). Domain packages depend only on these
protocols so they can be tested with in-memory fakes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = [
    "AuditCategory",
    "AuditEvent",
    "AuditSink",
    "NotificationLevel",
    "Notification",
    "Notifier",
    "REDACTED",
]

REDACTED = "***"


class AuditCategory(StrEnum):
    CONFIG = "CONFIG"
    PREFLIGHT = "PREFLIGHT"
    SESSION_STATE = "SESSION_STATE"
    ORDER = "ORDER"
    EXECUTION = "EXECUTION"
    RECONCILIATION = "RECONCILIATION"
    RISK = "RISK"
    BROKER_CONNECTION = "BROKER_CONNECTION"
    AUTH = "AUTH"  # never contains secrets/tokens
    ACCOUNTING = "ACCOUNTING"
    SAFETY = "SAFETY"


@dataclass(frozen=True, slots=True, kw_only=True)
class AuditEvent:
    """Append-only audit record. ``details`` must be JSON-serialisable and must
    never contain secrets, tokens or client secrets (use :data:`REDACTED`)."""

    category: AuditCategory
    action: str
    occurred_at: datetime
    session_id: str | None = None
    actor: str = "system"
    details: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class AuditSink(Protocol):
    """Durable, append-only audit log."""

    def record(self, event: AuditEvent) -> None: ...


class NotificationLevel(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"  # e.g. EXIT_PENDING, reconciliation required, re-consent


@dataclass(frozen=True, slots=True, kw_only=True)
class Notification:
    level: NotificationLevel
    title: str
    message: str
    created_at: datetime
    session_id: str | None = None
    code: str | None = None


@runtime_checkable
class Notifier(Protocol):
    """Delivers user-facing alerts (dashboard feed at minimum)."""

    def notify(self, notification: Notification) -> None: ...
