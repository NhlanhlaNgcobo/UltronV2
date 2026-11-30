"""Durable execution contracts (v1.3 section 5; acceptance tests 14, 15, 22;
v1.3 scenarios S1-S5, S7).

Design rules every implementation must follow:

1. **Outbox first.** An :class:`OrderIntentRecord` (unique ``command_id`` and
   ``client_order_id``) is persisted in status ``PERSISTED`` *before* any
   submission. Dispatch atomically claims it (``PERSISTED -> DISPATCHING``)
   under the current lease **fencing token**; only then is the request sent.
   A crash after the claim leaves the intent ``DISPATCHING``: on restart it is
   treated as possibly sent and reconciled, never resent blindly.
2. **No exactly-once claim.** Duplicate delivery is expected; event
   processing is idempotent by :func:`execution_event_key` (durably stored
   before applying). Out-of-order events never move an intent backwards
   (:func:`intent_transition_allowed`); fills are booked by deal id
   regardless of order status (late fills after cancellation are applied,
   protected and reconciled - S5).
3. **UNKNOWN is not a rejection.** A timeout after send marks the intent
   ``UNKNOWN``; exposure is reconciled (``order_absence_proven``) before any
   resubmission, which always uses a new ``command_id`` and
   ``client_order_id`` (acceptance test 22, S2, S3).
4. **Atomic risk reservations** (:class:`RiskReservationBook`): the sized
   worst-case loss (incl. costs/slippage) of every pending order and every
   open position is reserved against ``loss_capacity = equity - loss_floor``
   in one atomic check-and-insert, so two simultaneous signals cannot
   overspend (S1). Reservations are created before the intent is persisted,
   converted when filled, released when the order dies unfilled or the
   position closes.
5. **Priority.** Dispatch order is :class:`CommandPriority`: emergency >
   protective (stops, exits, flatten, cancel entry orders) > reconciliation >
   entries > research/historical requests. Rate-limit budget is spent on
   protective actions first.
6. **Bounded retry with escalation** (:class:`RetryPolicy`). Entries are not
   retried after an ambiguous outcome; protective commands back off up to a
   maximum and *keep retrying* at that interval (an EXIT_PENDING position is
   never abandoned when a retry budget is exhausted), escalating alerts.
7. **Protection verification.** After every fill (including partial and late
   fills) the actual broker stop must cover the filled quantity at no less
   than the sized distance within ``protection_verify_timeout_seconds``.
   Failure latches ``PROTECTION_FAILURE`` (emergency), blocks entries and
   runs emergency flattening; exposure keeps being reported until closure is
   verified (S7). Pausing entries never cancels protection.
8. **Ownership change.** A new lease holder first reconciles every intent in
   ``DISPATCHING`` / ``UNKNOWN`` / ``CANCEL_REQUESTED`` before new entries.

Revision 3.1 additions:

9. **One reservation owner.** :class:`EntrySubmitter` (WP-X ``OrderManager``)
   is the *only* caller of ``RiskReservationBook.try_reserve``. The decision
   pipeline (WP-D) passes it the sized entry; a :class:`ReservationRefusal`
   becomes a NO_TRADE. The ``DecisionRecord`` is written *after* the
   submission result (ENTRY_APPROVED needs the reservation id).
10. **Fenced reservation changes.** ``convert`` / ``release`` take the
    ``LeaseGrant``; a stale worker cannot lower committed risk. An event whose
    conversion is refused stays unapplied in ``BrokerEventStore`` and is
    replayed by the current holder.
11. **Orphaned reservations.** A crash between ``try_reserve`` and
    ``OutboxStore.persist`` leaves a HELD reservation with no intent. On
    STARTUP and OWNERSHIP_CHANGE the reconciler calls
    ``release_orphans`` (reason ``ORPHANED_BEFORE_PERSIST``).
12. **Pre-dispatch guard.** Before claiming an OPEN intent the dispatcher asks
    the injected :class:`PreDispatchGuard` (entries still permitted by
    state/controls, intent age <= ``max_entry_queue_age_seconds``, quote
    fresh, spread within filter). A refusal moves the intent to
    ``ABANDONED_UNSENT`` and releases its reservation. Stop and emergency stop
    abandon every PERSISTED OPEN intent of the session before closing exposure.
13. **Route from the handle.** :func:`check_dispatch_route` takes the
    environment of the account handle actually used for the send (never a
    config value) and requires it to equal ``OrderIntentRecord.environment``.
14. **Execution quality.** Every OPEN intent records ``decision_at`` and the
    ``decision_reference_price`` (executable side at decision time); the event
    processor derives :class:`ExecutionQuality` (latency, slippage in bps and
    pips) on the first fill and stores it with ``TradeStore``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Protocol, runtime_checkable

from backend.brokers.base import ExecutionEvent, OrderRequest, OrderResult, ProtectionAmendment
from backend.core.enums import BrokerEnvironment, ExecutionEventKind, ExitReason, Mode, Provider
from backend.core.errors import BrokerEnvironmentError
from backend.core.gates import GateDecision
from backend.core.lease import LeaseGrant
from backend.core.money import Money, to_decimal
from backend.core.safety import assert_execution_route
from backend.core.state import ObservedExposure

__all__ = [
    "CommandPriority",
    "CommandKind",
    "DEFAULT_PRIORITY",
    "IntentStatus",
    "TERMINAL_INTENT_STATUSES",
    "UNRESOLVED_INTENT_STATUSES",
    "INTENT_TRANSITIONS",
    "intent_transition_allowed",
    "OrderIntentRecord",
    "execution_event_key",
    "EventApplyResult",
    "FILL_EVENT_KINDS",
    "ReservationStatus",
    "RiskReservation",
    "ReservationRefusal",
    "RiskReservationBook",
    "RetryPolicy",
    "ProtectionVerification",
    "ProtectionVerifier",
    "ReconcileReason",
    "ReconcileResult",
    "Reconciler",
    "CommandDispatcher",
    "STATUS_EVENT_KINDS",
    "ORPHAN_RELEASE_REASON",
    "check_dispatch_route",
    "PreDispatchGuard",
    "EntrySubmission",
    "EntrySubmitter",
    "ExitController",
    "ExecutionQuality",
]


class CommandPriority(IntEnum):
    """Lower value dispatches first."""

    EMERGENCY = 0
    PROTECTIVE = 10
    RECONCILIATION = 20
    ENTRY = 50
    RESEARCH = 90


class CommandKind(StrEnum):
    OPEN_POSITION = "OPEN_POSITION"
    CLOSE_POSITION = "CLOSE_POSITION"
    AMEND_PROTECTION = "AMEND_PROTECTION"
    CANCEL_ORDER = "CANCEL_ORDER"
    AMEND_ORDER = "AMEND_ORDER"
    RECONCILE = "RECONCILE"
    RESEARCH_REQUEST = "RESEARCH_REQUEST"  # historical data / research fetches


DEFAULT_PRIORITY: dict[CommandKind, CommandPriority] = {
    CommandKind.OPEN_POSITION: CommandPriority.ENTRY,
    CommandKind.CLOSE_POSITION: CommandPriority.PROTECTIVE,
    CommandKind.AMEND_PROTECTION: CommandPriority.PROTECTIVE,
    CommandKind.CANCEL_ORDER: CommandPriority.PROTECTIVE,
    CommandKind.AMEND_ORDER: CommandPriority.ENTRY,
    CommandKind.RECONCILE: CommandPriority.RECONCILIATION,
    CommandKind.RESEARCH_REQUEST: CommandPriority.RESEARCH,
}


class IntentStatus(StrEnum):
    PERSISTED = "PERSISTED"  # durable, not yet claimed for dispatch
    DISPATCHING = "DISPATCHING"  # claimed under a fencing token; may have been sent
    ACKNOWLEDGED = "ACKNOWLEDGED"  # broker accepted (working / pending)
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"  # may carry executed quantity; late fills still applied
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"  # outcome ambiguous; reconcile before anything else
    RESOLVED_NOT_FOUND = "RESOLVED_NOT_FOUND"  # reconciliation proved it never reached the broker
    ABANDONED_UNSENT = "ABANDONED_UNSENT"  # never claimed (e.g. stop latched first)


TERMINAL_INTENT_STATUSES: frozenset[IntentStatus] = frozenset(
    {
        IntentStatus.FILLED,
        IntentStatus.CANCELLED,
        IntentStatus.REJECTED,
        IntentStatus.EXPIRED,
        IntentStatus.RESOLVED_NOT_FOUND,
        IntentStatus.ABANDONED_UNSENT,
    }
)
#: Count towards ``ObservedExposure.unresolved_order_outcomes`` (block completion and entries).
UNRESOLVED_INTENT_STATUSES: frozenset[IntentStatus] = frozenset(
    {IntentStatus.DISPATCHING, IntentStatus.UNKNOWN, IntentStatus.CANCEL_REQUESTED}
)

_I = IntentStatus
INTENT_TRANSITIONS: dict[IntentStatus, frozenset[IntentStatus]] = {
    _I.PERSISTED: frozenset({_I.DISPATCHING, _I.ABANDONED_UNSENT}),
    _I.DISPATCHING: frozenset(
        {_I.ACKNOWLEDGED, _I.PARTIALLY_FILLED, _I.FILLED, _I.REJECTED, _I.EXPIRED, _I.CANCELLED, _I.UNKNOWN}
    ),
    _I.ACKNOWLEDGED: frozenset(
        {_I.PARTIALLY_FILLED, _I.FILLED, _I.CANCEL_REQUESTED, _I.CANCELLED, _I.EXPIRED, _I.REJECTED, _I.UNKNOWN}
    ),
    _I.PARTIALLY_FILLED: frozenset(
        {_I.PARTIALLY_FILLED, _I.FILLED, _I.CANCEL_REQUESTED, _I.CANCELLED, _I.EXPIRED, _I.UNKNOWN}
    ),
    # Cancel/fill race: a fill may win; a cancel rejection returns to the working status.
    _I.CANCEL_REQUESTED: frozenset(
        {_I.CANCELLED, _I.PARTIALLY_FILLED, _I.FILLED, _I.ACKNOWLEDGED, _I.EXPIRED, _I.UNKNOWN}
    ),
    # Only reconciliation leaves UNKNOWN.
    _I.UNKNOWN: frozenset(
        {_I.ACKNOWLEDGED, _I.PARTIALLY_FILLED, _I.FILLED, _I.CANCELLED, _I.REJECTED, _I.EXPIRED, _I.RESOLVED_NOT_FOUND}
    ),
    _I.FILLED: frozenset(),
    _I.CANCELLED: frozenset(),
    _I.EXPIRED: frozenset(),
    # A fill reported after a rejection is inconsistent: reconcile.
    _I.REJECTED: frozenset({_I.UNKNOWN}),
    _I.RESOLVED_NOT_FOUND: frozenset(),
    _I.ABANDONED_UNSENT: frozenset(),
}


def intent_transition_allowed(current: IntentStatus, new: IntentStatus) -> bool:
    """Status transitions only move forward. A stale/out-of-order status event
    is ignored for status purposes (its deals are still booked by deal id)."""
    return new in INTENT_TRANSITIONS[current]


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderIntentRecord:
    """One outbox row. Exactly one of ``open_request`` / close / amend /
    cancel payloads is set according to ``kind``."""

    intent_id: str
    command_id: str  # unique per command; a retry is a new command
    session_id: str
    provider: Provider
    environment: BrokerEnvironment
    account_id: str
    kind: CommandKind
    priority: CommandPriority
    status: IntentStatus
    created_at: datetime
    version: int = 0
    client_order_id: str | None = None
    open_request: OrderRequest | None = None
    position_id: str | None = None
    close_quantity: Decimal | None = None
    expected_position_quantity: Decimal | None = None
    protection: ProtectionAmendment | None = None
    target_order_id: str | None = None  # cancel / amend target
    reservation_id: str | None = None
    retry_of_command_id: str | None = None
    dispatched_at: datetime | None = None
    dispatch_fencing_token: int | None = None
    attempts: int = 0
    broker_order_id: str | None = None
    filled_quantity: Decimal = Decimal(0)
    last_event_at: datetime | None = None
    last_result: OrderResult | None = None
    error_code: str | None = None
    late_fill: bool = False  # a fill arrived after a terminal cancel/expiry
    #: Revision 3.1 execution-quality inputs (OPEN intents).
    decision_id: str | None = None
    decision_at: datetime | None = None
    decision_reference_price: Decimal | None = None  # executable side at decision time

    def __post_init__(self) -> None:
        object.__setattr__(self, "filled_quantity", to_decimal(self.filled_quantity))
        for name in ("close_quantity", "expected_position_quantity", "decision_reference_price"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, to_decimal(value))
        if self.kind is CommandKind.OPEN_POSITION:
            if self.open_request is None or self.client_order_id != self.open_request.client_order_id:
                raise ValueError("OPEN intents carry their OrderRequest and its client_order_id")
            if self.reservation_id is None:
                raise ValueError("OPEN intents require a risk reservation")
            if self.decision_at is None or self.decision_reference_price is None:
                raise ValueError("OPEN intents record decision_at and decision_reference_price")
        if self.kind is CommandKind.CLOSE_POSITION and (
            not self.position_id or self.close_quantity is None or self.expected_position_quantity is None
        ):
            raise ValueError("CLOSE intents need position_id, close_quantity, expected_position_quantity")
        if self.kind is CommandKind.AMEND_PROTECTION and (not self.position_id or self.protection is None):
            raise ValueError("AMEND_PROTECTION needs position_id and protection")
        if self.kind in (CommandKind.CANCEL_ORDER, CommandKind.AMEND_ORDER) and not self.target_order_id:
            raise ValueError("cancel/amend intents need target_order_id")
        if self.kind is CommandKind.OPEN_POSITION and self.priority < CommandPriority.ENTRY:
            raise ValueError("entries can never be dispatched with protective priority")


#: Order-status kinds that occur at most once per (order, executed quantity).
STATUS_EVENT_KINDS: frozenset[ExecutionEventKind] = frozenset(
    {
        ExecutionEventKind.ORDER_ACCEPTED,
        ExecutionEventKind.ORDER_FILLED,
        ExecutionEventKind.ORDER_PARTIALLY_FILLED,
        ExecutionEventKind.ORDER_CANCELLED,
        ExecutionEventKind.ORDER_EXPIRED,
        ExecutionEventKind.ORDER_REJECTED,
    }
)


def execution_event_key(event: ExecutionEvent) -> str:
    """Idempotency key for durable event storage (duplicates are no-ops).
    Stores scope it by ``(provider, environment, account_id)``.

    * deal-bearing events: ``deal:<deal_id>`` (a deal is booked once whatever
      event delivered it - S6);
    * terminal/acceptance order statuses (:data:`STATUS_EVENT_KINDS`):
      ``order:<order_id|client_order_id>:<kind>:<executed qty>``;
    * repeatable order events (cancel rejected, amended, protection changed,
      other): the same plus ``:<occurred_at>`` so two distinct cancel
      rejections are both applied (revision 3.1);
    * position-only events: ``pos:<position_id>:<kind>:<occurred_at>``;
    * others: ``evt:<kind>:<account>:<occurred_at>:<raw_type>``.
    """
    if event.deal is not None:
        return f"deal:{event.deal.deal_id}"
    oid = event.order_id or (event.order.order_id if event.order else None) or event.client_order_id
    if oid:
        executed = event.order.executed_quantity if event.order is not None else ""
        key = f"order:{oid}:{event.kind}:{executed}"
        if event.kind not in STATUS_EVENT_KINDS:
            key += f":{event.occurred_at.isoformat()}"
        return key
    if event.position is not None:
        return f"pos:{event.position.position_id}:{event.kind}:{event.occurred_at.isoformat()}"
    return f"evt:{event.kind}:{event.account_id}:{event.occurred_at.isoformat()}:{event.raw_type or ''}"


class EventApplyResult(StrEnum):
    APPLIED = "APPLIED"
    DUPLICATE_IGNORED = "DUPLICATE_IGNORED"
    STALE_STATUS_IGNORED = "STALE_STATUS_IGNORED"  # out-of-order status; deals still booked
    LATE_FILL_APPLIED = "LATE_FILL_APPLIED"  # fill after cancel/expiry: protect + reconcile
    INCONSISTENT_RECONCILE = "INCONSISTENT_RECONCILE"  # e.g. fill after REJECTED -> UNKNOWN
    NOT_SESSION_OWNED = "NOT_SESSION_OWNED"  # routed elsewhere / ignored (never touched)


#: Event kinds that can carry executed quantity.
FILL_EVENT_KINDS: frozenset[ExecutionEventKind] = frozenset(
    {ExecutionEventKind.ORDER_FILLED, ExecutionEventKind.ORDER_PARTIALLY_FILLED}
)


# ---------------------------------------------------------------------------
# Risk reservations
# ---------------------------------------------------------------------------


class ReservationStatus(StrEnum):
    HELD = "HELD"  # pending order
    CONVERTED = "CONVERTED"  # (partly) filled; covers the open position until it closes
    RELEASED = "RELEASED"


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskReservation:
    reservation_id: str
    session_id: str
    intent_id: str | None
    canonical_symbol: str
    planned_loss: Money  # worst-case loss at stop incl. costs/slippage (account currency)
    margin: Money | None  # reserved collateral (not spending)
    notional: Money
    status: ReservationStatus
    created_at: datetime
    fencing_token: int
    position_id: str | None = None
    released_at: datetime | None = None
    release_reason: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ReservationRefusal:
    code: str  # SESSION_LOSS_ALLOWANCE | CONCURRENCY_LIMIT | NOTIONAL_EXPOSURE_CAP | VALUATION_STALE
    message: str
    committed: Money  # held + converted before this request
    capacity: Money


@runtime_checkable
class RiskReservationBook(Protocol):
    """Single source of committed session risk. Implementations perform the
    check and the insert in **one** transaction (SQLite ``BEGIN IMMEDIATE``)
    and verify the fencing token in the same transaction."""

    def try_reserve(
        self,
        *,
        session_id: str,
        canonical_symbol: str,
        planned_loss: Money,
        margin: Money | None,
        notional: Money,
        loss_capacity: Money,  # equity - loss_floor from a non-stale snapshot
        max_open_reservations: int,  # max_concurrent_positions
        max_notional: Money | None,
        fence: LeaseGrant,
        now: datetime,
    ) -> RiskReservation | ReservationRefusal: ...

    def attach_intent(self, reservation_id: str, intent_id: str, fence: LeaseGrant, now: datetime) -> None: ...

    def convert(
        self, reservation_id: str, position_id: str, planned_loss: Money, fence: LeaseGrant, now: datetime
    ) -> RiskReservation:
        """Filled: keep covering the position (planned loss may be re-sized
        down for a partial fill, never below the actual exposure's risk).
        Raises LeaseLostError for a stale fence (revision 3.1)."""
        ...

    def release(self, reservation_id: str, reason: str, fence: LeaseGrant, now: datetime) -> RiskReservation:
        """Raises LeaseLostError for a stale fence (revision 3.1)."""
        ...

    def release_orphans(
        self, session_id: str, persisted_intent_ids: frozenset[str], fence: LeaseGrant, now: datetime
    ) -> Sequence[RiskReservation]:
        """Release HELD reservations of the session whose ``intent_id`` is None
        or not in ``persisted_intent_ids`` (reason :data:`ORPHAN_RELEASE_REASON`)."""
        ...

    def committed(self, session_id: str) -> Money:
        """Sum of HELD + CONVERTED planned loss."""
        ...

    def held(self, session_id: str) -> Money:
        """Sum of HELD planned loss (``pending_reservations`` for the ledger)."""
        ...

    def active(self, session_id: str) -> Sequence[RiskReservation]: ...


ORPHAN_RELEASE_REASON = "ORPHANED_BEFORE_PERSIST"


# ---------------------------------------------------------------------------
# Retry, protection, reconciliation, dispatch
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class RetryPolicy:
    """Deterministic exponential backoff (jitter comes from a seeded RNG in
    the implementation). ``max_attempts=None`` means never give up - used
    for protective commands, whose delay plateaus at ``max_delay``."""

    initial_delay: timedelta
    max_delay: timedelta
    multiplier: Decimal = Decimal(2)
    max_attempts: int | None = None
    alert_after_attempts: int = 3

    def delay(self, attempt: int) -> timedelta:
        """Delay before retry number ``attempt`` (1-based)."""
        if attempt < 1:
            raise ValueError("attempt is 1-based")
        seconds = Decimal(str(self.initial_delay.total_seconds())) * (self.multiplier ** (attempt - 1))
        capped = min(seconds, Decimal(str(self.max_delay.total_seconds())))
        return timedelta(seconds=float(capped))  # timedelta boundary only; not money

    def exhausted(self, attempts: int) -> bool:
        return self.max_attempts is not None and attempts >= self.max_attempts

    def should_alert(self, attempts: int) -> bool:
        return attempts >= self.alert_after_attempts


@dataclass(frozen=True, slots=True, kw_only=True)
class ProtectionVerification:
    position_id: str
    filled_quantity: Decimal
    protected_quantity: Decimal  # quantity covered by the actual broker stop
    stop_loss: Decimal | None
    sized_stop_distance: Decimal
    actual_stop_distance: Decimal | None
    checked_at: datetime
    ok: bool
    failure_code: str | None = None  # NO_STOP | DISTANCE_TOO_WIDE | QUANTITY_UNCOVERED | TIMEOUT | AMEND_FAILED

    def __post_init__(self) -> None:
        if self.ok and self.failure_code is not None:
            raise ValueError("ok verification cannot carry a failure code")
        if not self.ok and self.failure_code is None:
            raise ValueError("failed verification needs a failure code")


@runtime_checkable
class ProtectionVerifier(Protocol):
    async def verify(self, session_id: str, position_id: str, now: datetime) -> ProtectionVerification: ...


class ReconcileReason(StrEnum):
    STARTUP = "STARTUP"
    RECONNECT = "RECONNECT"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
    OWNERSHIP_CHANGE = "OWNERSHIP_CHANGE"  # new lease holder
    PERIODIC = "PERIODIC"
    LATE_OR_INCONSISTENT_EVENT = "LATE_OR_INCONSISTENT_EVENT"
    PRE_COMPLETION = "PRE_COMPLETION"


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconcileResult:
    session_id: str
    reason: ReconcileReason
    observed: ObservedExposure
    resolved_intents: tuple[str, ...] = ()
    adopted_positions: tuple[str, ...] = ()
    discrepancies: tuple[str, ...] = ()
    entries_may_resume: bool = False  # False if anything is still unknown/incomplete
    completed_at: datetime | None = None


@runtime_checkable
class Reconciler(Protocol):
    async def reconcile(self, session_id: str, reason: ReconcileReason, fence: LeaseGrant, now: datetime) -> ReconcileResult: ...


@runtime_checkable
class CommandDispatcher(Protocol):
    """Priority queue in front of the broker account. Every dispatch: checks
    ``backend.core.safety.assert_execution_route``, claims the outbox intent
    under ``fence`` (raises LeaseLostError if not current), then sends."""

    async def enqueue(self, intent: OrderIntentRecord) -> None: ...

    async def dispatch_next(self, fence: LeaseGrant, now: datetime) -> OrderIntentRecord | None: ...


def check_dispatch_route(mode: Mode, intent: OrderIntentRecord, handle_environment: BrokerEnvironment) -> None:
    """Server-side route check on every send (revision 3.1, S13).
    ``handle_environment`` is ``execution_session.account.environment`` of the
    handle that will actually receive the request."""
    assert_execution_route(mode, handle_environment)
    if intent.environment is not handle_environment:
        raise BrokerEnvironmentError(
            f"intent {intent.intent_id} is for {intent.environment} but the handle is {handle_environment}"
        )


@runtime_checkable
class PreDispatchGuard(Protocol):
    """Injected into the dispatcher (implemented by the session engine, WP-D).
    Consulted for OPEN intents only; protective work is never guarded."""

    def check(self, intent: OrderIntentRecord, now: datetime) -> GateDecision: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class EntrySubmission:
    reservation: RiskReservation
    intent: OrderIntentRecord


@runtime_checkable
class EntrySubmitter(Protocol):
    """WP-X ``OrderManager``: the only caller of ``try_reserve``. Order:
    ``reserve_order_seq`` -> client_order_id -> ``try_reserve`` ->
    ``attach_intent`` -> ``OutboxStore.persist`` (PERSISTED) -> enqueue."""

    async def submit_entry(
        self,
        *,
        session_id: str,
        request: OrderRequest,  # sized; client_order_id is assigned by the submitter
        canonical_symbol: str,
        planned_loss: Money,
        margin: Money | None,
        notional: Money,
        loss_capacity: Money,
        max_open_reservations: int,
        max_notional: Money | None,
        decision_id: str,
        decision_reference_price: Decimal,
        fence: LeaseGrant,
        now: datetime,
    ) -> EntrySubmission | ReservationRefusal: ...


@runtime_checkable
class ExitController(Protocol):
    """WP-X ``ExitManager``. Position-specific closes only; never touches
    non-session-owned records; EXIT_PENDING is retried and never abandoned."""

    async def flatten_all(
        self, session_id: str, reason: ExitReason, priority: CommandPriority, fence: LeaseGrant, now: datetime
    ) -> Sequence[OrderIntentRecord]: ...

    async def close_position(
        self, session_id: str, position_id: str, reason: ExitReason, priority: CommandPriority,
        fence: LeaseGrant, now: datetime,
    ) -> OrderIntentRecord: ...

    async def cancel_entry_orders(self, session_id: str, fence: LeaseGrant, now: datetime) -> Sequence[OrderIntentRecord]:
        """Cancel working entry orders and abandon PERSISTED OPEN intents
        (``ABANDONED_UNSENT`` + reservation release)."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionQuality:
    """Decision-to-fill latency and realised slippage of one entry (spec
    section 7). ``slippage_bps`` is signed: positive = adverse."""

    intent_id: str
    session_id: str
    canonical_symbol: str
    decision_at: datetime
    dispatched_at: datetime | None
    first_fill_at: datetime
    decision_reference_price: Decimal
    average_fill_price: Decimal
    slippage_bps: Decimal
    slippage_pips: Decimal | None  # forex only; informational
    latency_ms: int

    def __post_init__(self) -> None:
        for name in ("decision_reference_price", "average_fill_price", "slippage_bps"):
            object.__setattr__(self, name, to_decimal(getattr(self, name)))
        if self.slippage_pips is not None:
            object.__setattr__(self, "slippage_pips", to_decimal(self.slippage_pips))
