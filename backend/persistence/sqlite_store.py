"""SQLite implementations of every persistence port (WP-F).

All records are stored as exact JSON (``backend.persistence.codec``) next to
the indexed columns that queries need. Every write runs in a
``BEGIN IMMEDIATE`` transaction (review finding: deferred transactions let a
check-then-insert race), so lease CAS, reservation checks, sequence
reservation and dispatch claims are atomic across threads and processes.

Fencing: every lease-guarded write re-reads the current fencing token of the
grant's scope inside the same transaction (``core.lease.check_grant``); a
worker that resumes after a takeover gets ``LeaseLostError`` (S4).
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    delete,
    event,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection

from backend.accounting.base import CostEntry, LedgerAmendment, LedgerEntry, LedgerEntryKind, RealisedTrade, SessionEquitySnapshot
from backend.brokers.base import AccountSnapshot, DealInfo, ExecutionEvent, OrderHistoryInfo
from backend.core.enums import BrokerEnvironment, Provider, SessionState
from backend.core.errors import LeaseLostError
from backend.core.lease import LeaseGrant, check_grant
from backend.core.money import Money
from backend.core.ports import AuditEvent, Notification
from backend.execution.base import (
    TERMINAL_INTENT_STATUSES,
    UNRESOLVED_INTENT_STATUSES,
    ExecutionQuality,
    IntentStatus,
    OrderIntentRecord,
    ReservationRefusal,
    ReservationStatus,
    RiskReservation,
    intent_transition_allowed,
)
from backend.persistence.codec import dumps, loads
from backend.persistence.db import make_engine
from backend.persistence.ports import (
    CommandState,
    ControlCommandRecord,
    DuplicateCommandError,
    PublishedReadModel,
    RunManifest,
    SessionPositionRecord,
    SessionRecord,
    StaleVersionError,
    StoredBrokerEvent,
)
from backend.core.lease import execution_lease_scope
from backend.sessions.base import DecisionRecord

__all__ = ["SqliteStores", "make_store_engine", "METADATA"]

METADATA = MetaData()

T_SESSIONS = Table("sessions", METADATA,
    Column("session_id", String(64), primary_key=True), Column("version", Integer, nullable=False),
    Column("state", String(32), nullable=False), Column("mode", String(32), nullable=False),
    Column("created_at", String(40), nullable=False), Column("body", Text, nullable=False),
    Column("order_seq", Integer, nullable=False, default=0))
T_LEASES = Table("leases", METADATA,
    Column("scope", String(200), primary_key=True), Column("holder", String(128), nullable=False),
    Column("token", Integer, nullable=False), Column("acquired_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False), Column("released", Integer, nullable=False, default=0))
T_INTENTS = Table("intents", METADATA,
    Column("intent_id", String(80), primary_key=True), Column("command_id", String(80), unique=True, nullable=False),
    Column("session_id", String(64), index=True, nullable=False), Column("client_order_id", String(64), index=True),
    Column("lease_scope", String(200), index=True, nullable=False), Column("status", String(32), nullable=False),
    Column("priority", Integer, nullable=False), Column("created_at", String(40), nullable=False),
    Column("body", Text, nullable=False))
T_RESERVATIONS = Table("reservations", METADATA,
    Column("reservation_id", String(80), primary_key=True), Column("session_id", String(64), index=True),
    Column("status", String(16), nullable=False), Column("body", Text, nullable=False))
T_EVENTS = Table("broker_events", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("provider", String(16), nullable=False),
    Column("environment", String(16), nullable=False), Column("account_id", String(80), nullable=False),
    Column("event_key", String(300), nullable=False), Column("session_id", String(64)),
    Column("received_at", String(40), nullable=False), Column("applied_result", String(40)),
    Column("body", Text, nullable=False),
    UniqueConstraint("provider", "environment", "account_id", "event_key", name="uq_event_scope"))
T_DECISIONS = Table("decisions", METADATA,
    Column("decision_id", String(80), primary_key=True), Column("session_id", String(64), index=True),
    Column("decided_at", String(40), nullable=False), Column("body", Text, nullable=False))
T_POSITIONS = Table("positions", METADATA,
    Column("session_id", String(64), primary_key=True), Column("position_id", String(80), primary_key=True),
    Column("open", Integer, nullable=False), Column("body", Text, nullable=False))
T_LEDGER = Table("ledger", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("session_id", String(64), index=True),
    Column("entry_id", String(300), nullable=False), Column("kind", String(16), nullable=False),
    Column("body", Text, nullable=False), Column("payload", Text, nullable=False),
    UniqueConstraint("session_id", "entry_id", name="uq_ledger_entry"))
T_ORDERS = Table("orders", METADATA,
    Column("session_id", String(64), primary_key=True), Column("order_id", String(80), primary_key=True),
    Column("body", Text, nullable=False))
T_TRADES = Table("realised_trades", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("session_id", String(64), index=True),
    Column("trade_key", String(200), nullable=False), Column("closed_at", String(40), nullable=False),
    Column("body", Text, nullable=False), UniqueConstraint("session_id", "trade_key", name="uq_trade"))
T_ACCOUNT_SNAPS = Table("account_snapshots", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("session_id", String(64), index=True),
    Column("as_of", String(40), nullable=False), Column("body", Text, nullable=False))
T_EQUITY = Table("equity_snapshots", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("session_id", String(64), index=True),
    Column("as_of", String(40), nullable=False), Column("body", Text, nullable=False))
T_QUALITY = Table("execution_quality", METADATA,
    Column("session_id", String(64), primary_key=True), Column("intent_id", String(80), primary_key=True),
    Column("body", Text, nullable=False))
T_RUNS = Table("runs", METADATA, Column("run_id", String(80), primary_key=True), Column("body", Text, nullable=False))
T_COMMANDS = Table("commands", METADATA,
    Column("command_id", String(80), primary_key=True), Column("session_id", String(64), index=True),
    Column("state", String(16), nullable=False), Column("created_at", String(40), nullable=False),
    Column("body", Text, nullable=False))
T_READ_MODELS = Table("read_models", METADATA,
    Column("session_id", String(64), primary_key=True), Column("body", Text, nullable=False))
T_HEARTBEATS = Table("heartbeats", METADATA,
    Column("worker_id", String(128), primary_key=True), Column("at", String(40), nullable=False))
T_AUDIT = Table("audit", METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True), Column("occurred_at", String(40), nullable=False),
    Column("category", String(32), nullable=False), Column("action", String(80), nullable=False),
    Column("session_id", String(64), index=True), Column("actor", String(80), nullable=False),
    Column("body", Text, nullable=False))
T_NOTIFICATIONS = Table("notifications", METADATA,
    Column("notification_id", String(80), primary_key=True), Column("created_at", String(40), nullable=False),
    Column("session_id", String(64), index=True), Column("level", String(16), nullable=False),
    Column("body", Text, nullable=False))


def make_store_engine(url: str | None = None) -> Engine:
    """Engine whose transactions all start with ``BEGIN IMMEDIATE``."""
    engine = make_engine(url)
    if engine.dialect.name == "sqlite":
        sync = os.environ.get("ULTRON_SQLITE_SYNCHRONOUS", "FULL").upper()
        if sync not in ("FULL", "NORMAL", "EXTRA"):
            raise ValueError("ULTRON_SQLITE_SYNCHRONOUS must be FULL, NORMAL or EXTRA")

        @event.listens_for(engine, "connect")
        def _sync(dbapi_conn: Any, _rec: Any) -> None:  # pragma: no cover - driver hook
            dbapi_conn.execute(f"PRAGMA synchronous={sync}")

        @event.listens_for(engine, "connect")
        def _no_autobegin(dbapi_conn: Any, _rec: Any) -> None:  # pragma: no cover - driver hook
            dbapi_conn.isolation_level = None

        @event.listens_for(engine, "begin")
        def _begin_immediate(conn: Connection) -> None:  # pragma: no cover - driver hook
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    METADATA.create_all(engine)
    return engine


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class SqliteStores:
    """Implements LeaseStore, SessionStore, OutboxStore, RiskReservationBook,
    BrokerEventStore, DecisionLogStore, TradeStore, RunStore,
    ControlCommandStore, ReadModelStore, AuditSink and Notifier."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @contextmanager
    def _tx(self) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            yield conn

    @contextmanager
    def _ro(self) -> Iterator[Connection]:
        """Read-only access: autocommit reads (no write lock, no fsync)."""
        with self.engine.connect() as conn:
            yield conn

    # ------------------------------------------------------------------ leases
    def _token(self, conn: Connection, scope: str) -> tuple[int | None, LeaseGrant | None]:
        row = conn.execute(select(T_LEASES).where(T_LEASES.c.scope == scope)).mappings().first()
        if row is None or row["released"]:
            return (row["token"] if row else None), None
        return row["token"], LeaseGrant(scope=scope, holder=row["holder"], fencing_token=row["token"],
                                        acquired_at=datetime.fromisoformat(row["acquired_at"]),
                                        expires_at=datetime.fromisoformat(row["expires_at"]))

    def _fence(self, conn: Connection, fence: LeaseGrant, now: datetime) -> None:
        token, current = self._token(conn, fence.scope)
        if current is None or current.holder != fence.holder:
            raise LeaseLostError(f"lease {fence.scope} is not held by {fence.holder}")
        check_grant(fence, current_token=token, now=now)
        if current.expires_at <= now:
            raise LeaseLostError("lease expired")

    def acquire(self, scope: str, holder: str, ttl: timedelta, now: datetime) -> LeaseGrant | None:
        with self._tx() as conn:
            token, current = self._token(conn, scope)
            if current is not None and current.expires_at > now and current.holder != holder:
                return None
            new_token = (token or 0) + 1
            grant = LeaseGrant(scope=scope, holder=holder, fencing_token=new_token, acquired_at=now,
                               expires_at=now + ttl)
            row = {"holder": holder, "token": new_token, "acquired_at": _iso(now), "expires_at": _iso(now + ttl),
                   "released": 0}
            if token is None:
                conn.execute(insert(T_LEASES).values(scope=scope, **row))
            else:
                conn.execute(update(T_LEASES).where(T_LEASES.c.scope == scope).values(**row))
            return grant

    def renew(self, grant: LeaseGrant, ttl: timedelta, now: datetime) -> LeaseGrant | None:
        with self._tx() as conn:
            token, current = self._token(conn, grant.scope)
            if current is None or token != grant.fencing_token or current.holder != grant.holder or current.expires_at <= now:
                return None
            conn.execute(update(T_LEASES).where(T_LEASES.c.scope == grant.scope).values(expires_at=_iso(now + ttl)))
            return LeaseGrant(scope=grant.scope, holder=grant.holder, fencing_token=grant.fencing_token,
                              acquired_at=grant.acquired_at, expires_at=now + ttl)

    def release(self, grant: LeaseGrant) -> None:
        with self._tx() as conn:
            token, _ = self._token(conn, grant.scope)
            if token == grant.fencing_token:
                conn.execute(update(T_LEASES).where(T_LEASES.c.scope == grant.scope).values(released=1))

    def current(self, scope: str) -> LeaseGrant | None:
        with self._ro() as conn:
            return self._token(conn, scope)[1]

    def assert_current(self, grant: LeaseGrant, now: datetime) -> None:
        with self._tx() as conn:
            self._fence(conn, grant, now)

    # ---------------------------------------------------------------- sessions
    def create(self, record: SessionRecord) -> None:
        with self._tx() as conn:
            conn.execute(insert(T_SESSIONS).values(
                session_id=record.session_id, version=record.version, state=str(record.state),
                mode=str(record.config.mode), created_at=_iso(record.created_at), body=dumps(record),
                order_seq=record.next_order_seq))

    @staticmethod
    def _rec(body: str, seq: int) -> SessionRecord:
        """The order sequence lives in its own column (never overwritten by a
        stale in-memory record); it is injected on read."""
        return _replace(loads(SessionRecord, body), next_order_seq=seq)

    def get(self, session_id: str) -> SessionRecord | None:
        with self._ro() as conn:
            row = conn.execute(select(T_SESSIONS.c.body, T_SESSIONS.c.order_seq)
                               .where(T_SESSIONS.c.session_id == session_id)).first()
        return self._rec(row[0], row[1]) if row else None

    def list_sessions(self) -> list[SessionRecord]:
        with self._ro() as conn:
            rows = conn.execute(select(T_SESSIONS.c.body, T_SESSIONS.c.order_seq)
                                .order_by(T_SESSIONS.c.created_at.desc())).all()
        return [self._rec(r[0], r[1]) for r in rows]

    def list_unfinished(self) -> Sequence[SessionRecord]:
        with self._ro() as conn:
            rows = conn.execute(select(T_SESSIONS.c.body, T_SESSIONS.c.order_seq)
                                .where(T_SESSIONS.c.state != str(SessionState.COMPLETED))).all()
        return [r for r in (self._rec(x[0], x[1]) for x in rows) if r.controls.started]

    def _save(self, conn: Connection, record: SessionRecord, expected_version: int, audit: Sequence[AuditEvent]) -> SessionRecord:
        row = conn.execute(select(T_SESSIONS.c.version, T_SESSIONS.c.body, T_SESSIONS.c.order_seq)
                           .where(T_SESSIONS.c.session_id == record.session_id)).first()
        if row is None:
            raise KeyError(record.session_id)
        if row[0] != expected_version:
            raise StaleVersionError(f"session {record.session_id}: version {row[0]} != expected {expected_version}")
        previous = loads(SessionRecord, row[1])
        record = _replace(record, next_order_seq=row[2])
        if not record.controls.can_follow(previous.controls):
            raise ValueError("controls are not a legal successor (latch/started can never be cleared)")
        new = _with_version(record, expected_version + 1)
        conn.execute(update(T_SESSIONS).where(T_SESSIONS.c.session_id == record.session_id).values(
            version=new.version, state=str(new.state), body=dumps(new)))
        for ev in audit:
            self._audit(conn, ev)
        return new

    def save_draft(self, record: SessionRecord, expected_version: int, now: datetime,
                   audit: Sequence[AuditEvent] = ()) -> SessionRecord:
        if record.controls.started:
            raise ValueError("save_draft is for never-started sessions only")
        with self._tx() as conn:
            return self._save(conn, record, expected_version, audit)

    def save_state(self, record: SessionRecord, fence: LeaseGrant, expected_version: int, now: datetime,
                   audit: Sequence[AuditEvent] = ()) -> SessionRecord:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            return self._save(conn, record, expected_version, audit)

    def reserve_order_seq(self, session_id: str, fence: LeaseGrant, now: datetime) -> int:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            row = conn.execute(select(T_SESSIONS.c.order_seq).where(T_SESSIONS.c.session_id == session_id)).first()
            if row is None:
                raise KeyError(session_id)
            seq = int(row[0])
            conn.execute(update(T_SESSIONS).where(T_SESSIONS.c.session_id == session_id).values(order_seq=seq + 1))
            return seq

    # ------------------------------------------------------------------ outbox
    def persist(self, intent: OrderIntentRecord, fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            existing = conn.execute(select(T_INTENTS.c.body).where(T_INTENTS.c.command_id == intent.command_id)).first()
            if existing is not None:
                prior = loads(OrderIntentRecord, existing[0])
                if prior.intent_id != intent.intent_id or prior.kind != intent.kind:
                    raise DuplicateCommandError(intent.command_id)
                return prior
            scope = execution_lease_scope(intent.provider, intent.environment, intent.account_id)
            conn.execute(insert(T_INTENTS).values(
                intent_id=intent.intent_id, command_id=intent.command_id, session_id=intent.session_id,
                client_order_id=intent.client_order_id, lease_scope=scope, status=str(intent.status),
                priority=int(intent.priority), created_at=_iso(intent.created_at), body=dumps(intent)))
            return intent

    def _intent(self, conn: Connection, intent_id: str) -> OrderIntentRecord:
        row = conn.execute(select(T_INTENTS.c.body).where(T_INTENTS.c.intent_id == intent_id)).first()
        if row is None:
            raise KeyError(intent_id)
        return loads(OrderIntentRecord, row[0])

    def _write_intent(self, conn: Connection, intent: OrderIntentRecord) -> None:
        conn.execute(update(T_INTENTS).where(T_INTENTS.c.intent_id == intent.intent_id).values(
            status=str(intent.status), body=dumps(intent), client_order_id=intent.client_order_id))

    def claim_for_dispatch(self, intent_id: str, fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            cur = self._intent(conn, intent_id)
            if cur.status is not IntentStatus.PERSISTED:
                raise StaleVersionError(f"intent {intent_id} is {cur.status}, not PERSISTED")
            new = _replace(cur, status=IntentStatus.DISPATCHING, dispatched_at=now,
                           dispatch_fencing_token=fence.fencing_token, attempts=cur.attempts + 1,
                           version=cur.version + 1)
            self._write_intent(conn, new)
            return new

    def update_status(self, intent_id: str, new_status: IntentStatus, *, expected_version: int, now: datetime,
                      filled_quantity: Decimal | None = None, broker_order_id: str | None = None,
                      position_id: str | None = None, error_code: str | None = None,
                      late_fill: bool | None = None, last_result: Any = None) -> OrderIntentRecord:
        with self._tx() as conn:
            cur = self._intent(conn, intent_id)
            if cur.version != expected_version:
                raise StaleVersionError(f"intent {intent_id}: version {cur.version} != {expected_version}")
            if new_status is not cur.status and not intent_transition_allowed(cur.status, new_status):
                raise ValueError(f"intent transition {cur.status} -> {new_status} not allowed")
            changes: dict[str, Any] = {"status": new_status, "version": cur.version + 1, "last_event_at": now}
            if filled_quantity is not None:
                changes["filled_quantity"] = filled_quantity
            if broker_order_id is not None:
                changes["broker_order_id"] = broker_order_id
            if position_id is not None:
                changes["position_id"] = position_id
            if error_code is not None:
                changes["error_code"] = error_code
            if late_fill is not None:
                changes["late_fill"] = late_fill
            if last_result is not None:
                changes["last_result"] = last_result
            new = _replace(cur, **changes)
            self._write_intent(conn, new)
            return new

    def get_intent(self, intent_id: str) -> OrderIntentRecord | None:
        with self._ro() as conn:
            try:
                return self._intent(conn, intent_id)
            except KeyError:
                return None

    def by_client_order_id(self, client_order_id: str) -> OrderIntentRecord | None:
        with self._ro() as conn:
            row = conn.execute(select(T_INTENTS.c.body).where(T_INTENTS.c.client_order_id == client_order_id)).first()
        return loads(OrderIntentRecord, row[0]) if row else None

    def unresolved(self, session_id: str) -> Sequence[OrderIntentRecord]:
        return [i for i in self.for_session(session_id) if i.status in UNRESOLVED_INTENT_STATUSES]

    def dispatchable(self, lease_scope: str) -> Sequence[OrderIntentRecord]:
        with self._ro() as conn:
            rows = conn.execute(select(T_INTENTS.c.body).where(and_(
                T_INTENTS.c.lease_scope == lease_scope, T_INTENTS.c.status == str(IntentStatus.PERSISTED)))
                .order_by(T_INTENTS.c.priority, T_INTENTS.c.created_at)).all()
        return [loads(OrderIntentRecord, r[0]) for r in rows]

    def for_session(self, session_id: str) -> Sequence[OrderIntentRecord]:
        with self._ro() as conn:
            rows = conn.execute(select(T_INTENTS.c.body).where(T_INTENTS.c.session_id == session_id)
                                .order_by(T_INTENTS.c.created_at)).all()
        return [loads(OrderIntentRecord, r[0]) for r in rows]

    def open_intents(self, session_id: str) -> Sequence[OrderIntentRecord]:
        return [i for i in self.for_session(session_id) if i.status not in TERMINAL_INTENT_STATUSES]

    # ------------------------------------------------------------ reservations
    def _reservations(self, conn: Connection, session_id: str) -> list[RiskReservation]:
        rows = conn.execute(select(T_RESERVATIONS.c.body).where(T_RESERVATIONS.c.session_id == session_id)).all()
        return [loads(RiskReservation, r[0]) for r in rows]

    def try_reserve(self, *, session_id: str, canonical_symbol: str, planned_loss: Money, margin: Money | None,
                    notional: Money, loss_capacity: Money, max_open_reservations: int, max_notional: Money | None,
                    fence: LeaseGrant, now: datetime) -> RiskReservation | ReservationRefusal:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            active = [r for r in self._reservations(conn, session_id) if r.status is not ReservationStatus.RELEASED]
            committed = sum((r.planned_loss for r in active), Money.zero(planned_loss.currency))
            if len(active) >= max_open_reservations:
                return ReservationRefusal(code="CONCURRENCY_LIMIT", message="maximum concurrent positions reached",
                                          committed=committed, capacity=loss_capacity)
            if committed + planned_loss > loss_capacity:
                return ReservationRefusal(code="LOSS_ALLOWANCE_EXHAUSTED",
                                          message=f"committed {committed} + {planned_loss} exceeds capacity {loss_capacity}",
                                          committed=committed, capacity=loss_capacity)
            if max_notional is not None:
                total = sum((r.notional for r in active), Money.zero(notional.currency)) + notional
                if total > max_notional:
                    return ReservationRefusal(code="NOTIONAL_LIMIT", message="notional cap would be exceeded",
                                              committed=committed, capacity=loss_capacity)
            res = RiskReservation(reservation_id=f"res-{uuid.uuid4().hex[:16]}", session_id=session_id, intent_id=None,
                                  canonical_symbol=canonical_symbol, planned_loss=planned_loss, margin=margin,
                                  notional=notional, status=ReservationStatus.HELD, created_at=now,
                                  fencing_token=fence.fencing_token, position_id=None, released_at=None,
                                  release_reason=None)
            conn.execute(insert(T_RESERVATIONS).values(reservation_id=res.reservation_id, session_id=session_id,
                                                       status=str(res.status), body=dumps(res)))
            return res

    def _res_update(self, reservation_id: str, fence: LeaseGrant, now: datetime, **changes: Any) -> RiskReservation:
        with self._tx() as conn:
            self._fence(conn, fence, now)
            row = conn.execute(select(T_RESERVATIONS.c.body).where(T_RESERVATIONS.c.reservation_id == reservation_id)).first()
            if row is None:
                raise KeyError(reservation_id)
            cur = loads(RiskReservation, row[0])
            if cur.status is ReservationStatus.RELEASED and changes.get("status") is not ReservationStatus.RELEASED:
                raise ValueError("released reservations are final")
            if cur.status is ReservationStatus.RELEASED:
                return cur
            new = _replace(cur, **changes)
            conn.execute(update(T_RESERVATIONS).where(T_RESERVATIONS.c.reservation_id == reservation_id)
                         .values(status=str(new.status), body=dumps(new)))
            return new

    def attach_intent(self, reservation_id: str, intent_id: str, fence: LeaseGrant, now: datetime) -> None:
        self._res_update(reservation_id, fence, now, intent_id=intent_id)

    def convert(self, reservation_id: str, position_id: str, planned_loss: Money, fence: LeaseGrant,
                now: datetime) -> RiskReservation:
        return self._res_update(reservation_id, fence, now, status=ReservationStatus.CONVERTED,
                                position_id=position_id, planned_loss=planned_loss)

    def release_reservation(self, reservation_id: str, reason: str, fence: LeaseGrant, now: datetime) -> RiskReservation:
        return self._res_update(reservation_id, fence, now, status=ReservationStatus.RELEASED, released_at=now,
                                release_reason=reason)

    def release_orphans(self, session_id: str, persisted_intent_ids: frozenset[str], fence: LeaseGrant,
                        now: datetime) -> Sequence[RiskReservation]:
        out = []
        for r in self.active_reservations(session_id):
            if r.status is ReservationStatus.HELD and (r.intent_id is None or r.intent_id not in persisted_intent_ids):
                out.append(self.release_reservation(r.reservation_id, "ORPHANED_BEFORE_PERSIST", fence, now))
        return out

    def active_reservations(self, session_id: str) -> Sequence[RiskReservation]:
        with self._ro() as conn:
            return [r for r in self._reservations(conn, session_id) if r.status is not ReservationStatus.RELEASED]

    def committed(self, session_id: str, currency: str) -> Money:
        return sum((r.planned_loss for r in self.active_reservations(session_id)), Money.zero(currency))

    def held(self, session_id: str, currency: str) -> Money:
        return sum((r.planned_loss for r in self.active_reservations(session_id) if r.status is ReservationStatus.HELD),
                   Money.zero(currency))

    def reservation_for_position(self, session_id: str, position_id: str) -> RiskReservation | None:
        for r in self.active_reservations(session_id):
            if r.position_id == position_id:
                return r
        return None

    # ----------------------------------------------------------- broker events
    def append_event(self, provider: Provider, environment: BrokerEnvironment, event_key: str, session_id: str | None,
                     ev: ExecutionEvent, received_at: datetime) -> StoredBrokerEvent | None:
        with self._tx() as conn:
            exists = conn.execute(select(T_EVENTS.c.seq).where(and_(
                T_EVENTS.c.provider == str(provider), T_EVENTS.c.environment == str(environment),
                T_EVENTS.c.account_id == ev.account_id, T_EVENTS.c.event_key == event_key))).first()
            if exists is not None:
                return None
            res = conn.execute(insert(T_EVENTS).values(
                provider=str(provider), environment=str(environment), account_id=ev.account_id, event_key=event_key,
                session_id=session_id, received_at=_iso(received_at), body=dumps(ev)))
            return StoredBrokerEvent(event_key=event_key, session_id=session_id, provider=provider,
                                     environment=environment, account_id=ev.account_id, event=ev,
                                     received_at=received_at, sequence=res.inserted_primary_key[0])

    def mark_event_applied(self, provider: Provider, environment: BrokerEnvironment, account_id: str, event_key: str,
                           result: str, now: datetime) -> None:
        with self._tx() as conn:
            conn.execute(update(T_EVENTS).where(and_(
                T_EVENTS.c.provider == str(provider), T_EVENTS.c.environment == str(environment),
                T_EVENTS.c.account_id == account_id, T_EVENTS.c.event_key == event_key)).values(applied_result=result))

    def unapplied_events(self, provider: Provider, environment: BrokerEnvironment, account_id: str) -> Sequence[StoredBrokerEvent]:
        with self._ro() as conn:
            rows = conn.execute(select(T_EVENTS).where(and_(
                T_EVENTS.c.provider == str(provider), T_EVENTS.c.environment == str(environment),
                T_EVENTS.c.account_id == account_id, T_EVENTS.c.applied_result.is_(None))).order_by(T_EVENTS.c.seq)
            ).mappings().all()
        return [StoredBrokerEvent(event_key=r["event_key"], session_id=r["session_id"], provider=provider,
                                  environment=environment, account_id=account_id,
                                  event=loads(ExecutionEvent, r["body"]),
                                  received_at=datetime.fromisoformat(r["received_at"]), sequence=r["seq"]) for r in rows]

    # --------------------------------------------------------------- decisions
    def append_decision(self, record: DecisionRecord) -> bool:
        with self._tx() as conn:
            if conn.execute(select(T_DECISIONS.c.decision_id).where(T_DECISIONS.c.decision_id == record.decision_id)).first():
                return False
            conn.execute(insert(T_DECISIONS).values(decision_id=record.decision_id, session_id=record.session_id,
                                                    decided_at=_iso(record.decided_at), body=record.model_dump_json()))
            return True

    def recent_decisions(self, session_id: str, limit: int = 100) -> Sequence[DecisionRecord]:
        with self._ro() as conn:
            rows = conn.execute(select(T_DECISIONS.c.body).where(T_DECISIONS.c.session_id == session_id)
                                .order_by(T_DECISIONS.c.decided_at.desc()).limit(limit)).all()
        return [DecisionRecord.model_validate_json(r[0]) for r in rows]

    # ------------------------------------------------------------------ trades
    def upsert_position(self, session_id: str, record: SessionPositionRecord) -> None:
        from backend.core.enums import PositionStatus
        is_open = 0 if record.position.status is PositionStatus.CLOSED else 1
        with self._tx() as conn:
            conn.execute(delete(T_POSITIONS).where(and_(T_POSITIONS.c.session_id == session_id,
                                                        T_POSITIONS.c.position_id == record.position.position_id)))
            conn.execute(insert(T_POSITIONS).values(session_id=session_id, position_id=record.position.position_id,
                                                    open=is_open, body=dumps(record)))

    def session_positions(self, session_id: str, *, open_only: bool = True) -> Sequence[SessionPositionRecord]:
        q = select(T_POSITIONS.c.body).where(T_POSITIONS.c.session_id == session_id)
        if open_only:
            q = q.where(T_POSITIONS.c.open == 1)
        with self._ro() as conn:
            rows = conn.execute(q).all()
        return [loads(SessionPositionRecord, r[0]) for r in rows]

    def _ledger_insert(self, session_id: str, entry_id: str, kind: LedgerEntryKind, payload: Any, body: str) -> bool:
        with self._tx() as conn:
            if conn.execute(select(T_LEDGER.c.seq).where(and_(T_LEDGER.c.session_id == session_id,
                                                              T_LEDGER.c.entry_id == entry_id))).first():
                return False
            conn.execute(insert(T_LEDGER).values(session_id=session_id, entry_id=entry_id, kind=str(kind),
                                                 body=body, payload=dumps(payload)))
            return True

    def record_deal(self, session_id: str, deal: DealInfo) -> bool:
        if not deal.status.is_execution:
            raise ValueError("non-execution deals are never stored as fills")
        return self._ledger_insert(session_id, LedgerEntry.deal_entry_id(deal.deal_id), LedgerEntryKind.DEAL, deal, "deal")

    def record_cost(self, session_id: str, cost: CostEntry) -> bool:
        return self._ledger_insert(session_id, LedgerEntry.cost_entry_id(cost.kind, cost.source_id),
                                   LedgerEntryKind.COST, cost, "cost")

    def record_amendment(self, session_id: str, amendment: LedgerAmendment) -> bool:
        return self._ledger_insert(session_id, f"amend:{amendment.amendment_id}", LedgerEntryKind.AMENDMENT,
                                   amendment, "amendment")

    def _ledger_rows(self, session_id: str) -> list[tuple[str, str, str]]:
        with self._ro() as conn:
            return [tuple(r) for r in conn.execute(select(T_LEDGER.c.kind, T_LEDGER.c.body, T_LEDGER.c.payload)
                                                   .where(T_LEDGER.c.session_id == session_id).order_by(T_LEDGER.c.seq)).all()]

    def deals_for_session(self, session_id: str) -> Sequence[DealInfo]:
        return [loads(DealInfo, p) for k, b, p in self._ledger_rows(session_id) if b == "deal"]

    def costs_for_session(self, session_id: str) -> Sequence[CostEntry]:
        return [loads(CostEntry, p) for k, b, p in self._ledger_rows(session_id) if b == "cost"]

    def amendments_for_session(self, session_id: str) -> Sequence[LedgerAmendment]:
        return [loads(LedgerAmendment, p) for k, b, p in self._ledger_rows(session_id) if b == "amendment"]

    def ledger_rows(self, session_id: str) -> list[tuple[str, Any]]:
        """(kind, object) in booking order - used to replay the in-memory ledger."""
        out: list[tuple[str, Any]] = []
        for _k, b, p in self._ledger_rows(session_id):
            tp = {"deal": DealInfo, "cost": CostEntry, "amendment": LedgerAmendment}[b]
            out.append((b, loads(tp, p)))
        return out

    def record_order(self, session_id: str, order: OrderHistoryInfo) -> None:
        with self._tx() as conn:
            conn.execute(delete(T_ORDERS).where(and_(T_ORDERS.c.session_id == session_id,
                                                     T_ORDERS.c.order_id == order.order_id)))
            conn.execute(insert(T_ORDERS).values(session_id=session_id, order_id=order.order_id, body=dumps(order)))

    def record_realised_trade(self, session_id: str, trade: RealisedTrade) -> bool:
        key = f"{trade.position_id}:{trade.closed_at.isoformat()}:{trade.quantity}"
        with self._tx() as conn:
            if conn.execute(select(T_TRADES.c.seq).where(and_(T_TRADES.c.session_id == session_id,
                                                              T_TRADES.c.trade_key == key))).first():
                return False
            conn.execute(insert(T_TRADES).values(session_id=session_id, trade_key=key,
                                                 closed_at=_iso(trade.closed_at), body=dumps(trade)))
            return True

    def realised_trades(self, session_id: str) -> Sequence[RealisedTrade]:
        with self._ro() as conn:
            rows = conn.execute(select(T_TRADES.c.body).where(T_TRADES.c.session_id == session_id)
                                .order_by(T_TRADES.c.closed_at)).all()
        return [loads(RealisedTrade, r[0]) for r in rows]

    def record_account_snapshot(self, session_id: str, snapshot: AccountSnapshot) -> None:
        with self._tx() as conn:
            conn.execute(insert(T_ACCOUNT_SNAPS).values(session_id=session_id, as_of=_iso(snapshot.as_of),
                                                        body=dumps(snapshot)))

    def latest_account_snapshot(self, session_id: str) -> AccountSnapshot | None:
        with self._ro() as conn:
            row = conn.execute(select(T_ACCOUNT_SNAPS.c.body).where(T_ACCOUNT_SNAPS.c.session_id == session_id)
                               .order_by(T_ACCOUNT_SNAPS.c.seq.desc()).limit(1)).first()
        return loads(AccountSnapshot, row[0]) if row else None

    def record_equity_snapshot(self, session_id: str, snapshot: SessionEquitySnapshot) -> None:
        with self._tx() as conn:
            conn.execute(insert(T_EQUITY).values(session_id=session_id, as_of=_iso(snapshot.as_of), body=dumps(snapshot)))

    def equity_series(self, session_id: str, start: datetime | None = None,
                      end: datetime | None = None) -> Sequence[SessionEquitySnapshot]:
        q = select(T_EQUITY.c.body).where(T_EQUITY.c.session_id == session_id)
        if start is not None:
            q = q.where(T_EQUITY.c.as_of >= _iso(start))
        if end is not None:
            q = q.where(T_EQUITY.c.as_of <= _iso(end))
        with self._ro() as conn:
            rows = conn.execute(q.order_by(T_EQUITY.c.seq)).all()
        return [loads(SessionEquitySnapshot, r[0]) for r in rows]

    def record_execution_quality(self, session_id: str, quality: ExecutionQuality) -> bool:
        with self._tx() as conn:
            if conn.execute(select(T_QUALITY.c.intent_id).where(and_(T_QUALITY.c.session_id == session_id,
                                                                     T_QUALITY.c.intent_id == quality.intent_id))).first():
                return False
            conn.execute(insert(T_QUALITY).values(session_id=session_id, intent_id=quality.intent_id, body=dumps(quality)))
            return True

    def execution_quality(self, session_id: str) -> Sequence[ExecutionQuality]:
        with self._ro() as conn:
            rows = conn.execute(select(T_QUALITY.c.body).where(T_QUALITY.c.session_id == session_id)).all()
        return [loads(ExecutionQuality, r[0]) for r in rows]

    # -------------------------------------------------------------------- runs
    def record_run(self, manifest: RunManifest) -> None:
        with self._tx() as conn:
            if conn.execute(select(T_RUNS.c.run_id).where(T_RUNS.c.run_id == manifest.run_id)).first() is None:
                conn.execute(insert(T_RUNS).values(run_id=manifest.run_id, body=dumps(manifest)))

    def get_run(self, run_id: str) -> RunManifest | None:
        with self._ro() as conn:
            row = conn.execute(select(T_RUNS.c.body).where(T_RUNS.c.run_id == run_id)).first()
        return loads(RunManifest, row[0]) if row else None

    # ---------------------------------------------------------------- commands
    def append_command(self, record: ControlCommandRecord) -> bool:
        with self._tx() as conn:
            if conn.execute(select(T_COMMANDS.c.command_id).where(T_COMMANDS.c.command_id == record.command_id)).first():
                return False
            conn.execute(insert(T_COMMANDS).values(command_id=record.command_id, session_id=record.session_id,
                                                   state=str(record.state), created_at=_iso(record.created_at),
                                                   body=dumps(record)))
            return True

    def pending_commands(self, session_id: str | None = None, limit: int = 100) -> Sequence[ControlCommandRecord]:
        q = select(T_COMMANDS.c.body).where(T_COMMANDS.c.state == str(CommandState.PENDING))
        if session_id is not None:
            q = q.where(T_COMMANDS.c.session_id == session_id)
        with self._ro() as conn:
            rows = conn.execute(q.order_by(T_COMMANDS.c.created_at).limit(limit)).all()
        return [loads(ControlCommandRecord, r[0]) for r in rows]

    def mark_command(self, command_id: str, state: CommandState, result_json: str | None, error_code: str | None,
                     now: datetime) -> ControlCommandRecord:
        with self._tx() as conn:
            row = conn.execute(select(T_COMMANDS.c.body).where(T_COMMANDS.c.command_id == command_id)).first()
            cur = loads(ControlCommandRecord, row[0])
            new = _replace(cur, state=state, result_json=result_json, error_code=error_code, applied_at=now)
            conn.execute(update(T_COMMANDS).where(T_COMMANDS.c.command_id == command_id)
                         .values(state=str(state), body=dumps(new)))
            return new

    def get_command(self, command_id: str) -> ControlCommandRecord | None:
        with self._ro() as conn:
            row = conn.execute(select(T_COMMANDS.c.body).where(T_COMMANDS.c.command_id == command_id)).first()
        return loads(ControlCommandRecord, row[0]) if row else None

    # -------------------------------------------------------------- read model
    def publish(self, session_id: str, payload_json: str, fence: LeaseGrant | None, now: datetime,
                stale_after: timedelta, worker_id: str | None = None) -> PublishedReadModel:
        with self._tx() as conn:
            if fence is not None:
                self._fence(conn, fence, now)
            if worker_id is not None:
                conn.execute(delete(T_HEARTBEATS).where(T_HEARTBEATS.c.worker_id == worker_id))
                conn.execute(insert(T_HEARTBEATS).values(worker_id=worker_id, at=_iso(now)))
            pub = PublishedReadModel(session_id=session_id, payload_json=payload_json, published_at=now,
                                     fencing_token=fence.fencing_token if fence else 0, stale_after=stale_after)
            conn.execute(delete(T_READ_MODELS).where(T_READ_MODELS.c.session_id == session_id))
            conn.execute(insert(T_READ_MODELS).values(session_id=session_id, body=dumps(pub)))
            return pub

    def latest_read_model(self, session_id: str) -> PublishedReadModel | None:
        with self._ro() as conn:
            row = conn.execute(select(T_READ_MODELS.c.body).where(T_READ_MODELS.c.session_id == session_id)).first()
        return loads(PublishedReadModel, row[0]) if row else None

    def heartbeat(self, worker_id: str, now: datetime) -> None:
        with self._tx() as conn:
            conn.execute(delete(T_HEARTBEATS).where(T_HEARTBEATS.c.worker_id == worker_id))
            conn.execute(insert(T_HEARTBEATS).values(worker_id=worker_id, at=_iso(now)))

    def last_heartbeat(self) -> datetime | None:
        with self._ro() as conn:
            rows = conn.execute(select(T_HEARTBEATS.c.at)).all()
        return max((datetime.fromisoformat(r[0]) for r in rows), default=None)

    # -------------------------------------------------------- audit / notices
    def _audit(self, conn: Connection, ev: AuditEvent) -> None:
        from backend.security.redaction import redact_mapping
        conn.execute(insert(T_AUDIT).values(occurred_at=_iso(ev.occurred_at), category=str(ev.category),
                                            action=ev.action, session_id=ev.session_id, actor=ev.actor,
                                            body=json.dumps(redact_mapping(dict(ev.details)), default=str)))

    def record_audit(self, event_: AuditEvent) -> None:
        with self._tx() as conn:
            self._audit(conn, event_)

    def audit_log(self, session_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q = select(T_AUDIT)
        if session_id is not None:
            q = q.where(T_AUDIT.c.session_id == session_id)
        with self._ro() as conn:
            rows = conn.execute(q.order_by(T_AUDIT.c.seq.desc()).limit(limit)).mappings().all()
        return [dict(r) for r in rows]

    def notify(self, notification: Notification) -> str:
        nid = f"n-{uuid.uuid4().hex[:16]}"
        with self._tx() as conn:
            conn.execute(insert(T_NOTIFICATIONS).values(notification_id=nid, created_at=_iso(notification.created_at),
                                                        session_id=notification.session_id,
                                                        level=str(notification.level), body=dumps(notification)))
        return nid

    def notifications(self, session_id: str | None = None, limit: int = 50) -> list[tuple[str, Notification]]:
        q = select(T_NOTIFICATIONS.c.notification_id, T_NOTIFICATIONS.c.body)
        if session_id is not None:
            q = q.where((T_NOTIFICATIONS.c.session_id == session_id) | T_NOTIFICATIONS.c.session_id.is_(None))
        with self._ro() as conn:
            rows = conn.execute(q.order_by(T_NOTIFICATIONS.c.created_at.desc()).limit(limit)).all()
        return [(r[0], loads(Notification, r[1])) for r in rows]


def _replace(obj: Any, **changes: Any) -> Any:
    import dataclasses
    return dataclasses.replace(obj, **changes)


def _with_version(record: SessionRecord, version: int) -> SessionRecord:
    return _replace(record, version=version)
