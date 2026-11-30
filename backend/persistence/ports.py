"""Persistence ports (frozen contract, revision 3 for v1.3).

The API/persistence package implements these on SQLite (``backend/persistence/``);
other packages use in-memory fakes in their tests. Implementations must:

* perform every guarded write and its **fencing check in one transaction**
  (``BEGIN IMMEDIATE`` on SQLite) - see :mod:`backend.core.lease`;
* never read the wall clock: every check uses the passed ``now``;
* keep the ledger, broker events, decision log, outbox history and audit
  log **append-only** (status columns of outbox rows move only forward via
  :func:`backend.execution.base.intent_transition_allowed`);
* label every row with the session's mode and broker environment so
  history is never mixed across Backtest / Research simulation / Paper /
  Broker Demo / Live (spec section 16, v1.3 section 4).

What must be persisted (spec sections 1, 9, 10, 16, 17; v1.3 sections 4-7):

==================================  =============================================
Item                                Port / field
==================================  =============================================
start, deadline                     ``SessionRecord.started_at`` / ``deadline``
frozen config + hash, strategy and  ``SessionRecord.config`` / ``config_hash``
model versions                      (tightenings: new config + hash + audit)
desired controls / stop latch       ``SessionRecord.controls`` (latch never cleared)
observed broker exposure            ``SessionRecord.observed``
outcome + report + amendments       ``SessionRecord.outcome`` / ``report``
timing plan (windows, cutoffs,      ``SessionRecord.timing_plan``
closures, maintenance, holidays)
resolved broker instrument ids      ``SessionRecord.resolved_instruments``
execution lease + fencing token     :class:`LeaseStore`
order intents (outbox)              :class:`OutboxStore`
risk reservations                   :class:`ReservationStore` (= RiskReservationBook)
durable broker events (dedupe)      :class:`BrokerEventStore`
decision log ("why no trade")       :class:`DecisionLogStore`
append-only ledger + amendments     :class:`TradeStore` (``ledger_entries`` ...)
account snapshots, equity series    :class:`TradeStore`
simulation seeds + config hashes    :class:`RunStore` (:class:`RunManifest`)
frozen research spec + model record ``SessionRecord.research_spec_hash`` /
                                    ``model_validation_record_id`` (rev 3.1)
API -> worker commands              :class:`ControlCommandStore` (rev 3.1)
worker -> API read model            :class:`ReadModelStore` (rev 3.1)
execution quality                   ``TradeStore.record_execution_quality``
==================================  =============================================

**Process split (revision 3.1).** Broker sockets and every lease-guarded
write live only in the supervised **worker process**
(``backend/app/worker_main.py``). The **API process**
(``backend/app/api_main.py``) never holds a lease. It:

* writes drafts directly (``SessionStore.create`` / ``save_draft``, pre-start
  only, no fence);
* performs the OAuth code exchange (HTTP to the token endpoint + token store;
  no broker socket);
* appends every other request - preflight, start, cancel draft, pause,
  resume, stop, emergency stop, tighten, account discovery/selection - to
  :class:`ControlCommandStore` (fence-free, append-only, idempotent on
  ``command_id``) and waits (bounded) for the worker's result;
* reads the dashboard from :class:`ReadModelStore` (published by the worker
  each cycle under its fence), the decision log from
  :class:`DecisionLogStore` and history from :class:`TradeStore`. A read
  model older than its ``stale_after`` is shown STALE; no published model
  and no worker heartbeat is DISCONNECTED - supervision is unaffected.

The worker polls ``pending`` (and may be woken by a local notification) and
applies each command under its fence via ``SessionStore.save_state`` and
``SessionControls.can_follow``, then ``mark_applied``.

**Scoping.** Broker records, events and outbox dispatch are scoped by
``(provider, environment, account_id)``; a PAPER / RESEARCH_SIMULATION
session executes on its own simulated account ``sim-<session_id>``
(:func:`simulated_execution_account_id`), and the simulator prefixes its
order/deal/position ids with the session id, so concurrent paper sessions
never share a lease scope, event key or broker id.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

from backend.accounting.base import (
    CostEntry,
    FrozenTarget,
    LedgerAmendment,
    LedgerEntry,
    RealisedTrade,
    SessionEquitySnapshot,
    SessionReport,
)
from backend.brokers.base import AccountSnapshot, DealInfo, ExecutionEvent, OrderHistoryInfo, PositionInfo
from backend.calendars.base import SessionTimingPlan
from backend.config.schema import SessionConfig
from backend.core.enums import BrokerEnvironment, Mode, Provider, RunKind, SessionOutcome, SessionState
from backend.core.errors import LeaseLostError
from backend.core.lease import LeaseGrant
from backend.core.money import Money, to_decimal
from backend.core.ports import AuditEvent
from backend.core.state import ObservedExposure, SessionControls
from backend.execution.base import ExecutionQuality, IntentStatus, OrderIntentRecord, RiskReservationBook
from backend.sessions.base import DecisionRecord
from backend.strategies.base import StrategyKey

__all__ = [
    "SessionRecord",
    "SessionPositionRecord",
    "LeaseLostError",
    "StaleVersionError",
    "DuplicateCommandError",
    "LeaseStore",
    "SessionStore",
    "TradeStore",
    "OutboxStore",
    "ReservationStore",
    "StoredBrokerEvent",
    "BrokerEventStore",
    "DecisionLogStore",
    "RunManifest",
    "RunStore",
    "SIMULATED_ACCOUNT_PREFIX",
    "simulated_execution_account_id",
    "WorkerCommandKind",
    "CommandState",
    "ControlCommandRecord",
    "ControlCommandStore",
    "PublishedReadModel",
    "ReadModelStore",
]

#: Per-session simulated execution account (revision 3.1).
SIMULATED_ACCOUNT_PREFIX = "sim-"


def simulated_execution_account_id(session_id: str) -> str:
    return f"{SIMULATED_ACCOUNT_PREFIX}{session_id}"


class StaleVersionError(Exception):
    """Optimistic-concurrency conflict on a session or outbox record."""


class DuplicateCommandError(Exception):
    """An intent with this ``command_id`` exists with different content."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionRecord:
    session_id: str
    config: SessionConfig
    state: SessionState
    version: int
    created_at: datetime
    controls: SessionControls = field(default_factory=SessionControls)
    observed: ObservedExposure | None = None
    config_hash: str | None = None  # frozen at Start (backend.config.schema.config_hash)
    started_at: datetime | None = None
    deadline: datetime | None = None  # started_at + duration_hours; never extended
    target: FrozenTarget | None = None
    timing_plan: SessionTimingPlan | None = None
    #: canonical symbol -> broker_instrument_id for this account, frozen at Start (spec section 17)
    resolved_instruments: Mapping[str, str] = field(default_factory=dict)
    #: True once a target crossing latched TARGET_TRIGGERED (for TRIGGERED_BUT_NOT_ACHIEVED).
    target_triggered: bool = False
    outcome: SessionOutcome | None = None
    report: SessionReport | None = None
    ended_at: datetime | None = None
    deals_watermark: datetime | None = None  # reconciliation catch-up point
    last_reconciled_at: datetime | None = None
    next_order_seq: int = 0
    #: Active blocker codes while BLOCKED / RECONCILING (shown in readiness panel).
    blockers: tuple[str, ...] = ()
    #: Frozen at Start (revision 3.1). The worker refuses to resume (BLOCKED
    #: ``SPEC_CHANGED``) if the registered spec's content_hash differs, and
    #: blocks entries if the record is revoked/expired/no longer approved.
    research_spec_hash: str | None = None
    model_validation_record_id: str | None = None  # None = insufficient-evidence no-trade mode
    account_broker_name: str | None = None  # BrokerAccountRef.broker_name (evidence scope)
    execution_account_id: str | None = None  # sim-<session_id> or the DEMO account id

    def __post_init__(self) -> None:
        if self.state is SessionState.COMPLETED and self.outcome is None:
            raise ValueError("a COMPLETED session must carry its outcome")
        if self.controls.started and (
            self.started_at is None or self.config_hash is None or self.research_spec_hash is None
            or self.execution_account_id is None
        ):
            raise ValueError(
                "a started session must record started_at, config_hash, research_spec_hash and execution_account_id"
            )

    @property
    def mode(self) -> Mode:
        return self.config.mode


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionPositionRecord:
    """A session position with the session-side facts the broker does not hold
    (spec section 16 position table, time exits after restart)."""

    position: PositionInfo
    strategy: StrategyKey  # always the session key; there is no signal-injection path (rev 3.1)
    planned_stop_risk: Money  # SizingDecision.planned_loss_at_stop (account currency)
    stop_loss_distance: Decimal  # authoritative sized distance
    entry_probability: Decimal | None
    expected_holding: timedelta
    exit_deadline: datetime  # min(opened + max_holding, forced exit, deadline)
    entry_client_order_id: str | None = None
    reservation_id: str | None = None
    protection_verified_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "stop_loss_distance", to_decimal(self.stop_loss_distance))
        if self.entry_probability is not None:
            object.__setattr__(self, "entry_probability", to_decimal(self.entry_probability))


@runtime_checkable
class LeaseStore(Protocol):
    """Execution-owner leases with monotonic fencing tokens (backend.core.lease)."""

    def acquire(self, scope: str, holder: str, ttl: timedelta, now: datetime) -> LeaseGrant | None:
        """Atomic CAS. A new holder gets ``previous_token + 1``; the current
        holder re-acquiring keeps its token. None if held by someone else and
        unexpired at ``now``."""
        ...

    def renew(self, grant: LeaseGrant, ttl: timedelta, now: datetime) -> LeaseGrant | None:
        """Extend an unexpired, current grant (same token). None if lost."""
        ...

    def release(self, grant: LeaseGrant) -> None: ...

    def current(self, scope: str) -> LeaseGrant | None: ...

    def assert_current(self, grant: LeaseGrant, now: datetime) -> None:
        """Raise LeaseLostError unless ``grant`` is current and unexpired."""
        ...


@runtime_checkable
class SessionStore(Protocol):
    def create(self, record: SessionRecord) -> None: ...

    def get(self, session_id: str) -> SessionRecord | None: ...

    def list_unfinished(self) -> Sequence[SessionRecord]:
        """Sessions not in a terminal state (for crash recovery on startup)."""
        ...

    def save_draft(self, record: SessionRecord, expected_version: int, now: datetime,
                   audit: Sequence[AuditEvent] = ()) -> SessionRecord:
        """Pre-start writes (no lease needed; ``controls.started`` must be False)."""
        ...

    def save_state(
        self,
        record: SessionRecord,
        fence: LeaseGrant,
        expected_version: int,
        now: datetime,
        audit: Sequence[AuditEvent] = (),
    ) -> SessionRecord:
        """Persist ``record`` with ``version = expected_version + 1`` and append
        ``audit`` in the same transaction. Raises LeaseLostError (fence not
        current / expired at ``now``) or StaleVersionError. Refuses any
        ``controls`` that is not a legal successor
        (``SessionControls.can_follow``): the latch and ``started`` are never
        cleared."""
        ...

    def reserve_order_seq(self, session_id: str, fence: LeaseGrant, now: datetime) -> int:
        """Atomically reserve the next client-order sequence number *before*
        the intent is persisted. Raises LeaseLostError if the fence is stale."""
        ...


@runtime_checkable
class OutboxStore(Protocol):
    """Durable order intents (backend.execution.base)."""

    def persist(self, intent: OrderIntentRecord, fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        """Insert in PERSISTED. Idempotent on ``command_id`` (same content ->
        existing row; different content -> DuplicateCommandError)."""
        ...

    def claim_for_dispatch(self, intent_id: str, fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        """Atomically ``PERSISTED -> DISPATCHING`` recording the fencing token
        and ``attempts + 1``. Raises LeaseLostError if the fence is stale."""
        ...

    def update_status(
        self,
        intent_id: str,
        new_status: IntentStatus,
        *,
        expected_version: int,
        now: datetime,
        filled_quantity: Decimal | None = None,
        broker_order_id: str | None = None,
        position_id: str | None = None,
        error_code: str | None = None,
        late_fill: bool | None = None,
    ) -> OrderIntentRecord:
        """Forward-only status change (``intent_transition_allowed``);
        ``filled_quantity`` may only increase. Event processing calls this
        without a fence (events must be recorded even after a takeover)."""
        ...

    def get(self, intent_id: str) -> OrderIntentRecord | None: ...

    def by_client_order_id(self, client_order_id: str) -> OrderIntentRecord | None: ...

    def unresolved(self, session_id: str) -> Sequence[OrderIntentRecord]:
        """Intents in UNRESOLVED_INTENT_STATUSES (reconcile before entries)."""
        ...

    def dispatchable(self, lease_scope: str) -> Sequence[OrderIntentRecord]:
        """PERSISTED intents of the execution account named by ``lease_scope``
        (``execution_lease_scope(provider, environment, account_id)``) ordered
        by (priority, created_at)."""
        ...

    def for_session(self, session_id: str) -> Sequence[OrderIntentRecord]: ...


@runtime_checkable
class ReservationStore(RiskReservationBook, Protocol):
    """SQLite implementation of the atomic risk reservation book."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredBrokerEvent:
    event_key: str  # backend.execution.base.execution_event_key
    session_id: str | None
    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    event: ExecutionEvent
    received_at: datetime
    sequence: int  # local arrival order


@runtime_checkable
class BrokerEventStore(Protocol):
    """Durable inbox: events are stored *before* they are applied."""

    def append(
        self, provider: Provider, environment: BrokerEnvironment, event_key: str, session_id: str | None,
        event: ExecutionEvent, received_at: datetime,
    ) -> StoredBrokerEvent | None:
        """Insert; return None if ``(provider, environment, event.account_id,
        event_key)`` was already stored (duplicate). Uniqueness is never global."""
        ...

    def mark_applied(
        self, provider: Provider, environment: BrokerEnvironment, account_id: str, event_key: str,
        result: str, now: datetime,
    ) -> None: ...

    def unapplied(self, provider: Provider, environment: BrokerEnvironment, account_id: str) -> Sequence[StoredBrokerEvent]:
        """Stored but not yet applied (replayed after a crash or a refused,
        stale-fence application)."""
        ...


@runtime_checkable
class DecisionLogStore(Protocol):
    def append(self, record: DecisionRecord) -> bool:
        """Idempotent on ``decision_id``."""
        ...

    def recent(self, session_id: str, limit: int = 100) -> Sequence[DecisionRecord]: ...


@runtime_checkable
class TradeStore(Protocol):
    """Durable trade history keyed by (provider, environment, account, broker id).
    Ledger tables are append-only."""

    def upsert_position(self, session_id: str, record: SessionPositionRecord) -> None: ...

    def session_positions(self, session_id: str, *, open_only: bool = True) -> Sequence[SessionPositionRecord]: ...

    def record_deal(self, session_id: str, deal: DealInfo) -> bool:
        """Append ``LedgerEntry(kind=DEAL)`` if new; return False if already
        recorded (idempotent on deal id). Raises ValueError for non-execution
        deal statuses."""
        ...

    def record_cost(self, session_id: str, cost: CostEntry) -> bool:
        """Idempotent on ``(kind, source_id)``."""
        ...

    def record_amendment(self, session_id: str, amendment: LedgerAmendment) -> bool:
        """Idempotent on ``amendment_id``; allowed after COMPLETED."""
        ...

    def ledger_entries(self, session_id: str) -> Sequence[LedgerEntry]: ...

    def record_order(self, session_id: str, order: OrderHistoryInfo) -> None:
        """Upsert broker order history (by order_id) for reconciliation/audit."""
        ...

    def record_realised_trade(self, session_id: str, trade: RealisedTrade) -> bool:
        """Idempotent on ``(position_id, closed_at)``."""
        ...

    def record_account_snapshot(self, session_id: str, snapshot: AccountSnapshot) -> None: ...

    def record_equity_snapshot(self, session_id: str, snapshot: SessionEquitySnapshot) -> None: ...

    def deals_for_session(self, session_id: str) -> Sequence[DealInfo]: ...

    def costs_for_session(self, session_id: str) -> Sequence[CostEntry]: ...

    def realised_trades(self, session_id: str) -> Sequence[RealisedTrade]: ...

    def equity_series(
        self, session_id: str, start: datetime | None = None, end: datetime | None = None
    ) -> Sequence[SessionEquitySnapshot]:
        """Time-ordered session equity snapshots (equity chart; derived from
        the same ledger as the totals)."""
        ...

    def latest_account_snapshot(self, session_id: str) -> AccountSnapshot | None: ...

    def record_execution_quality(self, session_id: str, quality: ExecutionQuality) -> bool:
        """Idempotent on ``intent_id`` (revision 3.1)."""
        ...

    def execution_quality(self, session_id: str) -> Sequence[ExecutionQuality]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class RunManifest:
    """Reproducibility record of any simulation/backtest/session run (v1.3 section 4)."""

    run_id: str
    run_kind: RunKind
    session_id: str | None
    environment: BrokerEnvironment
    seed: int
    config_hash: str
    research_spec_hash: str | None
    fill_policy_id: str
    fill_policy_hash: str
    data_source: str
    data_licence: str
    data_resolution: str
    candle_only: bool
    code_revision: str
    started_at: datetime
    notes: str = ""


@runtime_checkable
class RunStore(Protocol):
    def record_run(self, manifest: RunManifest) -> None: ...

    def get_run(self, run_id: str) -> RunManifest | None: ...


# ---------------------------------------------------------------------------
# Revision 3.1: API -> worker commands and worker -> API read model
# ---------------------------------------------------------------------------


class WorkerCommandKind(StrEnum):
    PREFLIGHT = "PREFLIGHT"
    START = "START"
    CANCEL_DRAFT = "CANCEL_DRAFT"
    PAUSE_ENTRIES = "PAUSE_ENTRIES"
    RESUME_ENTRIES = "RESUME_ENTRIES"
    STOP_AND_FLATTEN = "STOP_AND_FLATTEN"  # always SessionEndReason.USER_STOPPED
    EMERGENCY_STOP = "EMERGENCY_STOP"  # always SessionEndReason.EMERGENCY_STOP
    TIGHTEN_CONFIG = "TIGHTEN_CONFIG"
    DISCOVER_ACCOUNTS = "DISCOVER_ACCOUNTS"
    SELECT_ACCOUNT = "SELECT_ACCOUNT"


class CommandState(StrEnum):
    PENDING = "PENDING"
    APPLIED = "APPLIED"
    REFUSED = "REFUSED"  # e.g. resume after the latch, loosening change
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True, kw_only=True)
class ControlCommandRecord:
    command_id: str  # idempotency key (client-supplied or API-generated)
    kind: WorkerCommandKind
    session_id: str | None  # None for account discovery/selection
    actor: str  # authenticated API actor; audited
    payload_json: str  # e.g. tighten changes + expected_version; never secrets
    created_at: datetime
    state: CommandState = CommandState.PENDING
    result_json: str | None = None  # serialised DTO (PreflightResult, StartResult, DashboardState...)
    applied_at: datetime | None = None
    error_code: str | None = None


@runtime_checkable
class ControlCommandStore(Protocol):
    """Fence-free, append-only command queue from the API to the worker.
    Appending never changes session state; only the worker applies commands,
    under its lease, through ``SessionStore.save_state``."""

    def append(self, record: ControlCommandRecord) -> bool:
        """False if ``command_id`` already exists (same content: no-op; different
        content raises DuplicateCommandError)."""
        ...

    def pending(self, session_id: str | None = None, limit: int = 100) -> Sequence[ControlCommandRecord]:
        """PENDING commands in ``created_at`` order (EMERGENCY_STOP first)."""
        ...

    def mark_applied(
        self, command_id: str, state: CommandState, result_json: str | None, error_code: str | None, now: datetime
    ) -> ControlCommandRecord: ...

    def get(self, command_id: str) -> ControlCommandRecord | None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PublishedReadModel:
    session_id: str
    payload_json: str  # backend.services.dto.DashboardState JSON
    published_at: datetime
    fencing_token: int
    stale_after: timedelta


@runtime_checkable
class ReadModelStore(Protocol):
    """Worker-published dashboard snapshots plus a worker heartbeat."""

    def publish(self, session_id: str, payload_json: str, fence: LeaseGrant, now: datetime,
                stale_after: timedelta) -> PublishedReadModel:
        """Upsert the latest snapshot; LeaseLostError for a stale fence."""
        ...

    def latest(self, session_id: str) -> PublishedReadModel | None: ...

    def heartbeat(self, worker_id: str, now: datetime) -> None: ...

    def last_heartbeat(self) -> datetime | None: ...
