"""Per-session execution engine (WP-X): outbox, dispatcher, event processor,
risk reservations, protection verification, exits and reconciliation.

Implements ``EntrySubmitter``, ``ExitController``, ``CommandDispatcher``,
``ProtectionVerifier`` and ``Reconciler`` (``backend/execution/base.py``)
over the SQLite stores. Invariants (v1.3 sections 5, 7; acceptance tests 14,
15, 22; scenarios S1-S5, S7):

* **Outbox first.** An order intent and its atomic risk reservation are
  persisted before any send; ``claim_for_dispatch`` moves PERSISTED ->
  DISPATCHING under the current fencing token. A DISPATCHING intent found
  after a crash counts as possibly sent and is reconciled, never resent.
* **Timeout is not rejection.** An exception or UNKNOWN result moves the intent
  to UNKNOWN; it is retried only after a complete snapshot proves the order
  absent (``order_absence_proven``), with a NEW client order id.
* **Store before apply.** Every execution event is stored under
  ``execution_event_key`` before it is applied; duplicates are no-ops.
* **Ownership.** Only records carrying this session's client order id or label
  (or a position already known to this session) are applied; everything else
  is UNRELATED/OTHER_SESSION and never touched (T15). On a netting account an
  entry is refused when it would merge with or reverse non-session exposure
  (T14, ``netting_entry_permitted``).
* **Exits by position id** only, never a generic opposite order. An UNKNOWN
  close is never resent: the position is re-read and a fresh close computed.
* **Protection** is verified after every fill; a missing/too-close stop is
  amended immediately and, if that fails, the caller latches
  PROTECTION_FAILURE and flattens at EMERGENCY priority (S7).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from backend.accounting.base import RealisedTrade
from backend.accounting.ledger import InMemorySessionLedger
from backend.brokers.base import (
    BrokerAccountSession,
    DealInfo,
    ExecutionEvent,
    OrderRequest,
    OrderResult,
    PositionInfo,
    ProtectionAmendment,
    ReconciliationSnapshot,
    order_absence_proven,
)
from backend.core.enums import (
    BrokerEnvironment,
    Direction,
    ExecutionEventKind,
    ExitReason,
    Mode,
    OrderHistoryStatus,
    OrderIntent,
    OrderOutcome,
    Ownership,
    PositionStatus,
    Provider,
)
from backend.core.errors import LeaseLostError
from backend.core.gates import GateDecision
from backend.core.ids import make_client_order_id, parse_client_order_id, parse_session_label, session_label
from backend.core.lease import LeaseGrant, execution_lease_scope
from backend.core.money import Money
from backend.core.ports import Notification, NotificationLevel
from backend.core.state import ObservedExposure
from backend.execution.base import (
    DEFAULT_PRIORITY,
    FILL_EVENT_KINDS,
    TERMINAL_INTENT_STATUSES,
    UNRESOLVED_INTENT_STATUSES,
    CommandKind,
    CommandPriority,
    EntrySubmission,
    EventApplyResult,
    ExecutionQuality,
    IntentStatus,
    OrderIntentRecord,
    ProtectionVerification,
    ReconcileReason,
    ReconcileResult,
    ReservationRefusal,
    ReservationStatus,
    check_dispatch_route,
    execution_event_key,
    intent_transition_allowed,
)
from backend.persistence.ports import SessionPositionRecord
from backend.persistence.sqlite_store import SqliteStores
from backend.strategies.base import StrategyKey

__all__ = ["ExecutionEngine", "PositionMeta", "DispatchOutcome"]


@dataclass
class PositionMeta:
    """Entry-time facts attached to a session position."""

    planned_loss: Money
    stop_distance: Decimal
    probability: Decimal | None
    expected_holding: timedelta
    client_order_id: str | None
    reservation_id: str | None


@dataclass
class DispatchOutcome:
    intent: OrderIntentRecord
    result: OrderResult | None
    error: str | None = None


@dataclass
class _ExitState:
    attempts: int = 0
    next_attempt_at: datetime | None = None
    reason: ExitReason | None = None


class ExecutionEngine:
    def __init__(
        self,
        *,
        session_id: str,
        mode: Mode,
        provider: Provider,
        environment: BrokerEnvironment,
        handle: BrokerAccountSession,
        stores: SqliteStores,
        ledger: InMemorySessionLedger,
        strategy_key: StrategyKey,
        account_currency: str,
        clock: Callable[[], datetime],
        exit_retry_initial: timedelta = timedelta(seconds=2),
        exit_retry_max: timedelta = timedelta(seconds=60),
        exit_alert_after: int = 5,
        max_holding: timedelta = timedelta(minutes=15),
        pre_dispatch_guard: Callable[[OrderIntentRecord, datetime], GateDecision] | None = None,
    ) -> None:
        self.session_id = session_id
        self.mode = mode
        self.provider = provider
        self.environment = environment
        self.handle = handle
        self.stores = stores
        self.ledger = ledger
        self.key = strategy_key
        self.ccy = account_currency
        self.clock = clock
        self.account_id = handle.account.account_id
        self.scope = execution_lease_scope(provider, environment, self.account_id)
        self._short = session_id.replace("-", "")[:12].lower()
        self._label = session_label(session_id)
        self._exit_initial = exit_retry_initial
        self._exit_max = exit_retry_max
        self._exit_alert_after = exit_alert_after
        self._max_holding = max_holding
        self._guard = pre_dispatch_guard
        self._exits: dict[str, _ExitState] = {}
        self._pending_verification: dict[str, datetime] = {}
        self.protection_failures: list[ProtectionVerification] = []
        self.server_closes: list[tuple[str, ExitReason]] = []
        self._positions: dict[str, PositionInfo] = {}

    # ------------------------------------------------------------ ownership
    def owns(self, *, client_order_id: str | None = None, label: str | None = None,
             position_id: str | None = None) -> Ownership:
        parsed = parse_client_order_id(client_order_id)
        if parsed is not None:
            return Ownership.SESSION_OWNED if parsed[0] == self._short else Ownership.OTHER_SESSION
        lab = parse_session_label(label)
        if lab is not None:
            return Ownership.SESSION_OWNED if lab == self.session_id else Ownership.OTHER_SESSION
        if position_id is not None and (position_id in self._positions or any(
                r.position.position_id == position_id for r in self.stores.session_positions(self.session_id, open_only=False))):
            return Ownership.SESSION_OWNED
        return Ownership.UNRELATED

    def _attribute(self, pos: PositionInfo) -> PositionInfo:
        own = self.owns(client_order_id=pos.client_order_id, label=pos.label, position_id=pos.position_id)
        return dataclasses.replace(pos, ownership=own, session_id=self.session_id if own is Ownership.SESSION_OWNED else None)

    def _attribute_deal(self, deal: DealInfo) -> DealInfo:
        own = self.owns(client_order_id=deal.client_order_id, label=deal.label, position_id=deal.position_id)
        return dataclasses.replace(deal, ownership=own, session_id=self.session_id if own is Ownership.SESSION_OWNED else None)

    # ----------------------------------------------------------- submission
    def submit_entry(self, *, request_template: OrderRequest, canonical_symbol: str, planned_loss: Money,
                     margin: Money | None, notional: Money, loss_capacity: Money, max_open_reservations: int,
                     max_notional: Money | None, decision_id: str, decision_reference_price: Decimal,
                     fence: LeaseGrant, now: datetime) -> EntrySubmission | ReservationRefusal:
        """The only caller of ``try_reserve``: seq -> client id -> reserve -> persist."""
        seq = self.stores.reserve_order_seq(self.session_id, fence, now)
        coid = make_client_order_id(self.session_id, seq)
        res = self.stores.try_reserve(session_id=self.session_id, canonical_symbol=canonical_symbol,
                                      planned_loss=planned_loss, margin=margin, notional=notional,
                                      loss_capacity=loss_capacity, max_open_reservations=max_open_reservations,
                                      max_notional=max_notional, fence=fence, now=now)
        if isinstance(res, ReservationRefusal):
            return res
        request = dataclasses.replace(request_template, client_order_id=coid, label=self._label,
                                      session_id=self.session_id, account_id=self.account_id, created_at=now)
        intent = OrderIntentRecord(
            intent_id=f"int-{uuid.uuid4().hex[:20]}", command_id=f"cmd-{uuid.uuid4().hex[:20]}",
            session_id=self.session_id, provider=self.provider, environment=self.environment,
            account_id=self.account_id, kind=CommandKind.OPEN_POSITION,
            priority=DEFAULT_PRIORITY[CommandKind.OPEN_POSITION], status=IntentStatus.PERSISTED, created_at=now,
            version=1, client_order_id=coid, open_request=request, position_id=None, close_quantity=None,
            expected_position_quantity=None, protection=None, target_order_id=None,
            reservation_id=res.reservation_id, retry_of_command_id=None, dispatched_at=None,
            dispatch_fencing_token=None, attempts=0, broker_order_id=None, filled_quantity=Decimal(0),
            last_event_at=None, last_result=None, error_code=None, late_fill=False, decision_id=decision_id,
            decision_at=now, decision_reference_price=decision_reference_price,
        )
        intent = self.stores.persist(intent, fence, now)
        self.stores.attach_intent(res.reservation_id, intent.intent_id, fence, now)
        return EntrySubmission(reservation=res, intent=intent)

    def _close_intent(self, position: PositionInfo, reason: ExitReason, priority: CommandPriority,
                      fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        intent = OrderIntentRecord(
            intent_id=f"int-{uuid.uuid4().hex[:20]}", command_id=f"cmd-{uuid.uuid4().hex[:20]}",
            session_id=self.session_id, provider=self.provider, environment=self.environment,
            account_id=self.account_id, kind=CommandKind.CLOSE_POSITION, priority=priority,
            status=IntentStatus.PERSISTED, created_at=now, version=1, client_order_id=None, open_request=None,
            position_id=position.position_id, close_quantity=position.quantity,
            expected_position_quantity=position.quantity, protection=None, target_order_id=None,
            reservation_id=None, retry_of_command_id=None, dispatched_at=None, dispatch_fencing_token=None,
            attempts=0, broker_order_id=None, filled_quantity=Decimal(0), last_event_at=None, last_result=None,
            error_code=str(reason), late_fill=False, decision_id=None, decision_at=now, decision_reference_price=None,
        )
        return self.stores.persist(intent, fence, now)

    def _active_close(self, position_id: str) -> OrderIntentRecord | None:
        for i in self.stores.open_intents(self.session_id):
            if i.kind is CommandKind.CLOSE_POSITION and i.position_id == position_id:
                return i
        return None

    def close_position(self, position_id: str, reason: ExitReason, priority: CommandPriority, fence: LeaseGrant,
                       now: datetime) -> OrderIntentRecord | None:
        """Queue a position-specific close (idempotent per position, backoff on retries)."""
        pos = self._positions.get(position_id)
        if pos is None or pos.ownership is not Ownership.SESSION_OWNED:
            return None
        active = self._active_close(position_id)
        if active is not None:
            if priority < active.priority and active.status is IntentStatus.PERSISTED:
                pass  # already queued; the dispatcher always serves the lowest priority value first
            return active
        st = self._exits.setdefault(position_id, _ExitState())
        st.reason = st.reason or reason
        if st.next_attempt_at is not None and now < st.next_attempt_at and priority is not CommandPriority.EMERGENCY:
            return None
        return self._close_intent(pos, reason, priority, fence, now)

    def flatten_all(self, reason: ExitReason, priority: CommandPriority, fence: LeaseGrant,
                    now: datetime) -> list[OrderIntentRecord]:
        out = []
        for pid, pos in list(self._positions.items()):
            if pos.ownership is Ownership.SESSION_OWNED and pos.status is not PositionStatus.CLOSED:
                i = self.close_position(pid, reason, priority, fence, now)
                if i is not None:
                    out.append(i)
        return out

    def cancel_entry_orders(self, fence: LeaseGrant, now: datetime) -> list[OrderIntentRecord]:
        """Abandon queued (unsent) entries; acknowledged pending entries are
        cancelled at the broker by id (market IOC entries simply resolve)."""
        out = []
        for i in self.stores.open_intents(self.session_id):
            if i.kind is not CommandKind.OPEN_POSITION:
                continue
            if i.status is IntentStatus.PERSISTED:
                out.append(self._abandon(i, "STOPPING", fence, now))
        return out

    def _abandon(self, i: OrderIntentRecord, why: str, fence: LeaseGrant, now: datetime) -> OrderIntentRecord:
        new = self.stores.update_status(i.intent_id, IntentStatus.ABANDONED_UNSENT, expected_version=i.version,
                                        now=now, error_code=why)
        if i.reservation_id:
            self.stores.release_reservation(i.reservation_id, f"ABANDONED_UNSENT:{why}", fence, now)
        return new

    # ------------------------------------------------------------- dispatch
    async def dispatch(self, fence: LeaseGrant, now: datetime, *, max_items: int = 10) -> list[DispatchOutcome]:
        """Send PERSISTED intents in priority order (EMERGENCY first). Each send
        is preceded by a fencing check (claim) and the route check."""
        out: list[DispatchOutcome] = []
        for intent in list(self.stores.dispatchable(self.scope))[:max_items]:
            if intent.session_id != self.session_id:
                continue
            if intent.kind is CommandKind.OPEN_POSITION and self._guard is not None:
                g = self._guard(intent, now)
                if not g.allowed:
                    out.append(DispatchOutcome(intent=self._abandon(intent, g.code, fence, now), result=None, error=g.code))
                    continue
            check_dispatch_route(self.mode, intent, self.handle.account.environment)
            claimed = self.stores.claim_for_dispatch(intent.intent_id, fence, now)
            try:
                if claimed.kind is CommandKind.OPEN_POSITION:
                    assert claimed.open_request is not None
                    result = await self.handle.place_order(claimed.open_request)
                elif claimed.kind is CommandKind.CLOSE_POSITION:
                    result = await self.handle.close_position(
                        claimed.position_id or "", claimed.close_quantity or Decimal(0),
                        expected_position_quantity=claimed.expected_position_quantity or Decimal(0),
                        local_ref=claimed.command_id)
                elif claimed.kind is CommandKind.AMEND_PROTECTION:
                    assert claimed.protection is not None
                    result = await self.handle.amend_protection(claimed.position_id or "", claimed.protection)
                elif claimed.kind is CommandKind.CANCEL_ORDER:
                    result = await self.handle.cancel_order(claimed.target_order_id or "")
                else:
                    result = None
            except LeaseLostError:
                raise
            except Exception as exc:  # timeout / transport: the outcome is UNKNOWN, never a rejection
                cur = self.stores.get_intent(claimed.intent_id)
                assert cur is not None
                if cur.status is IntentStatus.DISPATCHING:
                    cur = self.stores.update_status(cur.intent_id, IntentStatus.UNKNOWN, expected_version=cur.version,
                                                    now=self.clock(), error_code=f"SEND_FAILED:{type(exc).__name__}")
                out.append(DispatchOutcome(intent=cur, result=None, error=str(exc)))
                continue
            out.append(DispatchOutcome(intent=self._apply_result(claimed, result, fence), result=result))
        return out

    def _apply_result(self, intent: OrderIntentRecord, result: OrderResult | None,
                      fence: LeaseGrant) -> OrderIntentRecord:
        now = self.clock()
        cur = self.stores.get_intent(intent.intent_id) or intent
        if result is None:
            return cur
        if cur.status is not IntentStatus.DISPATCHING:
            return cur  # events already advanced it (fill raced the response)
        if result.outcome is OrderOutcome.UNKNOWN:
            return self.stores.update_status(cur.intent_id, IntentStatus.UNKNOWN, expected_version=cur.version, now=now,
                                             error_code=result.error_code or "UNKNOWN_OUTCOME", last_result=result)
        if result.outcome is OrderOutcome.REJECTED:
            new = self.stores.update_status(cur.intent_id, IntentStatus.REJECTED, expected_version=cur.version, now=now,
                                            error_code=result.error_code, last_result=result)
            if cur.reservation_id:
                self.stores.release_reservation(cur.reservation_id, f"REJECTED:{result.error_code}", fence, now)
            if cur.kind is CommandKind.CLOSE_POSITION and cur.position_id:
                self._backoff(cur.position_id, now)
            return new
        status = {OrderOutcome.ACCEPTED: IntentStatus.ACKNOWLEDGED, OrderOutcome.FILLED: IntentStatus.FILLED,
                  OrderOutcome.PARTIALLY_FILLED: IntentStatus.PARTIALLY_FILLED,
                  OrderOutcome.CANCELLED: IntentStatus.CANCELLED, OrderOutcome.EXPIRED: IntentStatus.EXPIRED}[result.outcome]
        if cur.kind is CommandKind.AMEND_PROTECTION and status is IntentStatus.ACKNOWLEDGED:
            status = IntentStatus.FILLED  # an amendment completes on acknowledgement
        return self.stores.update_status(cur.intent_id, status, expected_version=cur.version, now=now,
                                         broker_order_id=result.broker_order_id, position_id=result.position_id,
                                         last_result=result)

    def _backoff(self, position_id: str, now: datetime) -> None:
        st = self._exits.setdefault(position_id, _ExitState())
        st.attempts += 1
        delay = min(self._exit_initial * (2 ** (st.attempts - 1)), self._exit_max)
        st.next_attempt_at = now + delay
        if st.attempts == self._exit_alert_after:
            self.stores.notify(Notification(level=NotificationLevel.CRITICAL, title="Exit not completing",
                                            message=f"Closing position {position_id} has failed {st.attempts} times; "
                                                    "retries continue and the position stays supervised.",
                                            created_at=now, session_id=self.session_id, code="EXIT_RETRYING"))

    def exit_attempts(self, position_id: str) -> int:
        return self._exits.get(position_id, _ExitState()).attempts

    # --------------------------------------------------------------- events
    async def on_event(self, ev: ExecutionEvent) -> EventApplyResult:
        """Store-before-apply, then apply (idempotent)."""
        now = self.clock()
        key = execution_event_key(ev)
        stored = self.stores.append_event(self.provider, self.environment, key, self.session_id, ev, now)
        if stored is None:
            return EventApplyResult.DUPLICATE_IGNORED
        result = self._apply_event(ev, now)
        self.stores.mark_event_applied(self.provider, self.environment, ev.account_id, key, str(result), now)
        return result

    def replay_unapplied(self) -> int:
        n = 0
        for st in self.stores.unapplied_events(self.provider, self.environment, self.account_id):
            if st.session_id == self.session_id:
                r = self._apply_event(st.event, self.clock())
                self.stores.mark_event_applied(self.provider, self.environment, self.account_id, st.event_key, str(r),
                                               self.clock())
                n += 1
        return n

    def _intent_for(self, ev: ExecutionEvent) -> OrderIntentRecord | None:
        if ev.client_order_id:
            i = self.stores.by_client_order_id(ev.client_order_id)
            if i is not None:
                return i
        oid = ev.order_id or (ev.order.order_id if ev.order else None)
        if oid:
            for i in self.stores.for_session(self.session_id):
                if i.broker_order_id == oid:
                    return i
        return None

    def _apply_event(self, ev: ExecutionEvent, now: datetime) -> EventApplyResult:
        if ev.kind is ExecutionEventKind.BALANCE_CHANGE:
            return EventApplyResult.NOT_SESSION_OWNED  # deposits/withdrawals never touch the session
        pos = self._attribute(ev.position) if ev.position is not None else None
        deal = self._attribute_deal(ev.deal) if ev.deal is not None else None
        coid = ev.client_order_id or (ev.order.client_order_id if ev.order else None)
        if pos is not None and pos.ownership is not Ownership.SESSION_OWNED and deal is None:
            return EventApplyResult.NOT_SESSION_OWNED
        if deal is not None and deal.ownership is not Ownership.SESSION_OWNED:
            return EventApplyResult.NOT_SESSION_OWNED
        if pos is None and deal is None and coid is not None and self.owns(client_order_id=coid) is not Ownership.SESSION_OWNED:
            return EventApplyResult.NOT_SESSION_OWNED
        intent = self._intent_for(ev)
        result = EventApplyResult.APPLIED

        if deal is not None and deal.status.is_execution:
            self.stores.record_deal(self.session_id, deal)
            self.ledger.record_deal(deal)
            for c in self.ledger.valuation_costs(deal):
                self.stores.record_cost(self.session_id, c)
            if deal.is_closing:
                for t in self.ledger.realised_trades():
                    if t.position_id == deal.position_id:
                        self.stores.record_realised_trade(self.session_id, t)
        if pos is not None:
            self._positions[pos.position_id] = pos
            if pos.status is PositionStatus.CLOSED or (deal is not None and deal.is_closing and pos.quantity <= 0):
                self._on_position_closed(pos, deal, intent, now)
            else:
                self._upsert_position(pos, intent, now)
                if deal is not None and not deal.is_closing:
                    self._pending_verification[pos.position_id] = now
        if ev.kind is ExecutionEventKind.FINANCING_CHARGED and pos is not None and pos.accrued_financing is not None:
            cost = self.ledger.book_financing(pos.position_id, pos.accrued_financing, ev.occurred_at)
            if cost is not None:
                self.stores.record_cost(self.session_id, cost)
        if ev.order is not None and self.owns(client_order_id=ev.order.client_order_id, label=ev.order.label,
                                              position_id=ev.order.position_id) is Ownership.SESSION_OWNED:
            self.stores.record_order(self.session_id, ev.order)
        if intent is not None:
            result = self._advance_intent(intent, ev, deal, pos, now)
        elif deal is not None and deal.is_closing and ev.is_server_event:
            reason = ExitReason.BROKER_STOP_OUT if deal.is_stop_out else (
                ExitReason.TAKE_PROFIT if "TAKE_PROFIT" in (ev.raw_type or "") else ExitReason.STOP_LOSS)
            self.server_closes.append((deal.position_id or "", reason))
        return result

    def _advance_intent(self, intent: OrderIntentRecord, ev: ExecutionEvent, deal: DealInfo | None,
                        pos: PositionInfo | None, now: datetime) -> EventApplyResult:
        target: IntentStatus | None = None
        if ev.kind in FILL_EVENT_KINDS:
            target = IntentStatus.FILLED if ev.kind is ExecutionEventKind.ORDER_FILLED else IntentStatus.PARTIALLY_FILLED
        elif ev.kind is ExecutionEventKind.ORDER_ACCEPTED:
            target = IntentStatus.ACKNOWLEDGED
        elif ev.kind is ExecutionEventKind.ORDER_REJECTED:
            target = IntentStatus.REJECTED
        elif ev.kind is ExecutionEventKind.ORDER_CANCELLED:
            target = IntentStatus.CANCELLED
        elif ev.kind is ExecutionEventKind.ORDER_EXPIRED:
            target = IntentStatus.EXPIRED
        if target is None:
            return EventApplyResult.APPLIED
        filled = intent.filled_quantity + (deal.quantity if deal is not None and not deal.is_closing
                                           and intent.kind is CommandKind.OPEN_POSITION else Decimal(0))
        if intent.kind is CommandKind.CLOSE_POSITION and deal is not None:
            filled = intent.filled_quantity + deal.quantity
        late = intent.status in (IntentStatus.CANCELLED, IntentStatus.EXPIRED) and target in (
            IntentStatus.FILLED, IntentStatus.PARTIALLY_FILLED)
        if late:
            # S5: a fill after cancellation is booked (above) and flagged; status stays terminal
            self._pending_verification[deal.position_id if deal and deal.position_id else ""] = now
            return EventApplyResult.LATE_FILL_APPLIED
        if intent.status is target or not intent_transition_allowed(intent.status, target):
            if intent.status is IntentStatus.REJECTED and target in (IntentStatus.FILLED, IntentStatus.PARTIALLY_FILLED):
                self.stores.update_status(intent.intent_id, IntentStatus.UNKNOWN, expected_version=intent.version,
                                          now=now, error_code="FILL_AFTER_REJECT")
                return EventApplyResult.INCONSISTENT_RECONCILE
            if intent.status is target and target is IntentStatus.PARTIALLY_FILLED:
                self.stores.update_status(intent.intent_id, target, expected_version=intent.version, now=now,
                                          filled_quantity=filled)
                return EventApplyResult.APPLIED
            return EventApplyResult.STALE_STATUS_IGNORED
        cur = self.stores.update_status(intent.intent_id, target, expected_version=intent.version, now=now,
                                        filled_quantity=filled, broker_order_id=ev.order_id,
                                        position_id=(pos.position_id if pos else None))
        if intent.kind is CommandKind.OPEN_POSITION and intent.reservation_id:
            fence = self._fence_or_none()
            if target in (IntentStatus.FILLED, IntentStatus.PARTIALLY_FILLED) and pos is not None and fence is not None:
                meta = self._meta_from_intent(intent)
                self.stores.convert(intent.reservation_id, pos.position_id, meta.planned_loss, fence, now)
                self.ledger.register_planned_risk(pos.position_id, meta.planned_loss)
                self._record_quality(cur, deal, now)
            elif target in (IntentStatus.REJECTED, IntentStatus.EXPIRED, IntentStatus.CANCELLED) and \
                    cur.filled_quantity == 0 and fence is not None:
                self.stores.release_reservation(intent.reservation_id, f"{target}", fence, now)
        if intent.kind is CommandKind.CLOSE_POSITION and target is IntentStatus.FILLED and intent.position_id:
            self._exits.pop(intent.position_id, None)
        if intent.kind is CommandKind.CLOSE_POSITION and target in (IntentStatus.REJECTED, IntentStatus.EXPIRED,
                                                                    IntentStatus.CANCELLED) and intent.position_id:
            self._backoff(intent.position_id, now)
        return EventApplyResult.APPLIED

    # the session engine sets this before dispatch/event handling
    fence: LeaseGrant | None = None

    def _fence_or_none(self) -> LeaseGrant | None:
        return self.fence

    def _meta_from_intent(self, intent: OrderIntentRecord) -> PositionMeta:
        res = None
        if intent.reservation_id:
            for r in self.stores.active_reservations(self.session_id):
                if r.reservation_id == intent.reservation_id:
                    res = r
        req = intent.open_request
        dist = req.protection.stop_loss_distance if req and req.protection and req.protection.stop_loss_distance else Decimal(0)
        return PositionMeta(planned_loss=res.planned_loss if res else Money.zero(self.ccy), stop_distance=dist,
                            probability=None, expected_holding=self._max_holding,
                            client_order_id=intent.client_order_id, reservation_id=intent.reservation_id)

    def _upsert_position(self, pos: PositionInfo, intent: OrderIntentRecord | None, now: datetime) -> None:
        existing = {r.position.position_id: r for r in self.stores.session_positions(self.session_id, open_only=False)}
        prev = existing.get(pos.position_id)
        if prev is not None:
            rec = dataclasses.replace(prev, position=pos)
        else:
            if intent is None and pos.client_order_id:
                intent = self.stores.by_client_order_id(pos.client_order_id)
            meta = self._meta_from_intent(intent) if intent is not None else PositionMeta(
                planned_loss=Money.zero(self.ccy), stop_distance=Decimal(0), probability=None,
                expected_holding=self._max_holding, client_order_id=pos.client_order_id, reservation_id=None)
            rec = SessionPositionRecord(position=pos, strategy=self.key, planned_stop_risk=meta.planned_loss,
                                        stop_loss_distance=meta.stop_distance, entry_probability=meta.probability,
                                        expected_holding=meta.expected_holding,
                                        exit_deadline=pos.opened_at + meta.expected_holding,
                                        entry_client_order_id=meta.client_order_id, reservation_id=meta.reservation_id,
                                        protection_verified_at=None)
        self.stores.upsert_position(self.session_id, rec)

    def _on_position_closed(self, pos: PositionInfo, deal: DealInfo | None, intent: OrderIntentRecord | None,
                            now: datetime) -> None:
        closed = dataclasses.replace(pos, status=PositionStatus.CLOSED)
        self._positions.pop(pos.position_id, None)
        self._pending_verification.pop(pos.position_id, None)
        existing = {r.position.position_id: r for r in self.stores.session_positions(self.session_id, open_only=False)}
        prev = existing.get(pos.position_id)
        if prev is not None:
            self.stores.upsert_position(self.session_id, dataclasses.replace(prev, position=closed))
        fence = self._fence_or_none()
        res = self.stores.reservation_for_position(self.session_id, pos.position_id)
        if res is not None and fence is not None:
            self.stores.release_reservation(res.reservation_id, "POSITION_CLOSED", fence, now)
        self._exits.pop(pos.position_id, None)

    def _record_quality(self, intent: OrderIntentRecord, deal: DealInfo | None, now: datetime) -> None:
        if deal is None or intent.decision_at is None or intent.decision_reference_price is None:
            return
        ref = intent.decision_reference_price
        adverse = (deal.execution_price - ref) if deal.direction is Direction.LONG else (ref - deal.execution_price)
        spec_pip = None
        try:
            spec_pip = self.ledger._instruments[deal.instrument_id].pip_size  # noqa: SLF001
        except KeyError:
            pass
        q = ExecutionQuality(
            intent_id=intent.intent_id, session_id=self.session_id, canonical_symbol=deal.canonical_symbol,
            decision_at=intent.decision_at, dispatched_at=intent.dispatched_at, first_fill_at=deal.executed_at,
            decision_reference_price=ref, average_fill_price=deal.execution_price,
            slippage_bps=(adverse / ref * Decimal(10_000)) if ref else Decimal(0),
            slippage_pips=(adverse / spec_pip) if spec_pip else None,
            latency_ms=max(0, int((deal.executed_at - intent.decision_at).total_seconds() * 1000)),
        )
        self.stores.record_execution_quality(self.session_id, q)

    # ----------------------------------------------------------- protection
    async def verify_protection(self, now: datetime, timeout: timedelta) -> list[ProtectionVerification]:
        """After fills: the actual broker SL must exist at >= the sized
        distance. Missing -> amend immediately; still missing after
        ``timeout`` -> failure (caller latches PROTECTION_FAILURE)."""
        failures = []
        recs = {r.position.position_id: r for r in self.stores.session_positions(self.session_id)}
        for pid, since in list(self._pending_verification.items()):
            pos = self._positions.get(pid)
            rec = recs.get(pid)
            if pos is None or rec is None:
                self._pending_verification.pop(pid, None)
                continue
            dist = abs(pos.entry_price - pos.stop_loss) if pos.stop_loss is not None else None
            needed = rec.stop_loss_distance
            ok = dist is not None and (needed == 0 or dist + Decimal("1e-9") >= needed)
            v = ProtectionVerification(position_id=pid, filled_quantity=pos.quantity, protected_quantity=pos.quantity if ok else Decimal(0),
                                       stop_loss=pos.stop_loss, sized_stop_distance=needed, actual_stop_distance=dist,
                                       checked_at=now, ok=ok, failure_code=None if ok else "STOP_MISSING_OR_TOO_CLOSE")
            if ok:
                self._pending_verification.pop(pid, None)
                self.stores.upsert_position(self.session_id, dataclasses.replace(rec, protection_verified_at=now))
                continue
            sign = 1 if pos.direction is Direction.LONG else -1
            stop = pos.entry_price - sign * (needed if needed > 0 else pos.entry_price * Decimal("0.003"))
            try:
                r = await self.handle.amend_protection(pid, ProtectionAmendment(stop_loss=stop))
                if r.outcome in (OrderOutcome.ACCEPTED, OrderOutcome.FILLED) and r.stop_loss is not None:
                    self._positions[pid] = dataclasses.replace(pos, stop_loss=r.stop_loss)
                    continue
            except Exception:  # noqa: BLE001 - any failure falls through to the timeout rule
                pass
            if now - since >= timeout:
                failures.append(v)
                self._pending_verification.pop(pid, None)
        self.protection_failures.extend(failures)
        return failures

    # -------------------------------------------------------- reconciliation
    async def reconcile(self, reason: ReconcileReason, fence: LeaseGrant, now: datetime,
                        history_since: datetime | None) -> ReconcileResult:
        snap: ReconciliationSnapshot = await self.handle.reconcile(history_since)
        resolved: list[str] = []
        adopted: list[str] = []
        discrepancies: list[str] = []
        positions = [self._attribute(p) for p in snap.positions]
        owned = [p for p in positions if p.ownership is Ownership.SESSION_OWNED]
        for p in owned:
            if p.position_id not in self._positions:
                adopted.append(p.position_id)
            self._positions[p.position_id] = p
            self._upsert_position(p, None, now)
        live_ids = {p.position_id for p in owned}
        for pid in [k for k in self._positions if k not in live_ids]:
            gone = self._positions[pid]
            self._on_position_closed(gone, None, None, now)
        # deals the ledger has not seen (lost responses, crash after submission)
        known = {d.deal_id for d in self.stores.deals_for_session(self.session_id)}
        for d in sorted(snap.deals_since, key=lambda x: x.executed_at):
            d2 = self._attribute_deal(d)
            if d2.ownership is Ownership.SESSION_OWNED and d2.deal_id not in known and d2.status.is_execution:
                self.stores.record_deal(self.session_id, d2)
                self.ledger.record_deal(d2)
        # unresolved intents: adopt or prove absent
        for intent in self.stores.unresolved(self.session_id):
            if intent.kind is CommandKind.OPEN_POSITION and intent.client_order_id:
                found = [o for o in snap.orders_since if o.client_order_id == intent.client_order_id]
                pos = [p for p in owned if p.client_order_id == intent.client_order_id]
                if pos or found:
                    status = IntentStatus.FILLED if pos or any(
                        o.status is OrderHistoryStatus.FILLED for o in found) else IntentStatus.ACKNOWLEDGED
                    if any(o.status is OrderHistoryStatus.REJECTED for o in found) and not pos:
                        status = IntentStatus.REJECTED
                    if intent_transition_allowed(intent.status, status):
                        self.stores.update_status(intent.intent_id, status, expected_version=intent.version, now=now,
                                                  position_id=pos[0].position_id if pos else None)
                    if pos and intent.reservation_id:
                        meta = self._meta_from_intent(intent)
                        self.stores.convert(intent.reservation_id, pos[0].position_id, meta.planned_loss, fence, now)
                        self.ledger.register_planned_risk(pos[0].position_id, meta.planned_loss)
                        self._pending_verification[pos[0].position_id] = now
                    elif status is IntentStatus.REJECTED and intent.reservation_id:
                        self.stores.release_reservation(intent.reservation_id, "REJECTED", fence, now)
                    resolved.append(intent.intent_id)
                elif order_absence_proven(snap, intent.client_order_id, intent.created_at):
                    if intent.status is IntentStatus.DISPATCHING:
                        intent = self.stores.update_status(intent.intent_id, IntentStatus.UNKNOWN,
                                                           expected_version=intent.version, now=now)
                    self.stores.update_status(intent.intent_id, IntentStatus.RESOLVED_NOT_FOUND,
                                              expected_version=intent.version, now=now)
                    if intent.reservation_id:
                        self.stores.release_reservation(intent.reservation_id, "RESOLVED_NOT_FOUND", fence, now)
                    resolved.append(intent.intent_id)
                else:
                    discrepancies.append(f"UNRESOLVED_ENTRY:{intent.intent_id}")
            elif intent.kind is CommandKind.CLOSE_POSITION:
                # never resend: the position is re-read; a fresh close is computed by the exit manager
                if intent.status is IntentStatus.DISPATCHING:
                    intent = self.stores.update_status(intent.intent_id, IntentStatus.UNKNOWN,
                                                       expected_version=intent.version, now=now)
                still = intent.position_id in live_ids
                final = IntentStatus.FILLED if not still else IntentStatus.RESOLVED_NOT_FOUND
                if intent_transition_allowed(intent.status, final):
                    self.stores.update_status(intent.intent_id, final, expected_version=intent.version, now=now)
                resolved.append(intent.intent_id)
            elif intent.status is IntentStatus.CANCEL_REQUESTED and snap.complete:
                self.stores.update_status(intent.intent_id, IntentStatus.CANCELLED, expected_version=intent.version,
                                          now=now)
                resolved.append(intent.intent_id)
        if reason in (ReconcileReason.STARTUP, ReconcileReason.OWNERSHIP_CHANGE):
            persisted = frozenset(i.intent_id for i in self.stores.for_session(self.session_id))
            self.stores.release_orphans(self.session_id, persisted, fence, now)
        unknown_records = sum(1 for p in positions if p.ownership is Ownership.UNKNOWN)
        entry_orders = sum(1 for o in snap.pending_orders if o.intent is OrderIntent.OPEN and self.owns(
            client_order_id=o.client_order_id, label=o.label) is Ownership.SESSION_OWNED)
        unresolved = len(self.stores.unresolved(self.session_id))
        observed = ObservedExposure(
            as_of=now, snapshot_complete=snap.complete, owned_open_positions=len(owned),
            executable_entry_orders=entry_orders, unresolved_order_outcomes=unresolved,
            unknown_ownership_records=unknown_records, residual_holdings=(), stale=False, stale_reason=None)
        ok = snap.complete and unresolved == 0 and unknown_records == 0
        return ReconcileResult(session_id=self.session_id, reason=reason, observed=observed,
                               resolved_intents=tuple(resolved), adopted_positions=tuple(adopted),
                               discrepancies=tuple(discrepancies), entries_may_resume=ok, completed_at=now)

    # ---------------------------------------------------------------- views
    def open_positions(self) -> list[PositionInfo]:
        return [p for p in self._positions.values()
                if p.ownership is Ownership.SESSION_OWNED and p.status is not PositionStatus.CLOSED]

    def all_known_positions(self) -> list[PositionInfo]:
        return list(self._positions.values())

    def unresolved_count(self) -> int:
        return len(self.stores.unresolved(self.session_id))

    def pending_entry_count(self) -> int:
        return sum(1 for i in self.stores.open_intents(self.session_id) if i.kind is CommandKind.OPEN_POSITION)

    def held_risk(self) -> Money:
        return self.stores.held(self.session_id, self.ccy)

