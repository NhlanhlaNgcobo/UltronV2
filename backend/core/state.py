"""Session state machine contract (v1.3 section 6): lifecycle states, the
*desired* control state, the *observed* broker exposure, allowed transitions
and the completion predicate.

The session engine (``backend/sessions``) is the only writer of session state
and must call :func:`assert_transition` before persisting a new state. See
docs/ARCHITECTURE.md section 6 for the narrative and diagram.

Three separate things are tracked and never conflated:

* **Lifecycle state** (:class:`~backend.core.enums.SessionState`) - what the
  engine is doing.
* **Desired control state** (:class:`SessionControls`) - what the user/system
  asked for: pause entries, stop-and-flatten, emergency stop. The stop latch
  ``stop_requested`` is set once and **never cleared** (also across restarts).
* **Observed broker exposure** (:class:`ObservedExposure`) - what the last
  reconciliation actually saw at the broker. A software fault never implies
  positions are closed: on a fault the last observation is kept and flagged
  stale, never zeroed.

Controls (v1.3 section 6):

* *Pause entries* (``entries_paused``): block new exposure; exits, stops and
  reconciliation continue; protection is never cancelled as a side effect.
  Reversible while no stop latch is set.
* *Stop and flatten* (``stop_requested``): latch, block entries, cancel entry
  orders, close owned exposure, reconcile, complete.
* *Emergency stop* (``emergency=True``): the same exposure-reduction intent
  with the **highest dispatch priority** and CRITICAL alerts. It never merely
  kills the worker.

Key invariants:

* New entries are permitted **only** in ``RUNNING``, with no latch and no
  pause, and then only if every entry gate passes.
* Protective exits run in every *managing* state and never depend on entry
  probability (spec section 15, acceptance test 24).
* While the latch is set no transition leads to ``RUNNING``,
  ``PAUSED_ENTRIES``, ``BLOCKED`` or a pre-start state.
* ``COMPLETED`` after start is reachable **only from RECONCILING** (completion
  must be verified) and only when :func:`completion_blockers` is empty: no
  owned positions, no executable entry orders, no unresolved order outcomes,
  no unknown ownership, a complete broker snapshot. Untradable crypto dust
  does not block completion but is disclosed as residual exposure.
* Before start, ``COMPLETED`` (outcome CANCELLED_BEFORE_START) is reachable
  from DRAFT / PREFLIGHT / READY / BLOCKED with the latch
  ``CANCELLED_BEFORE_START``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from backend.core.enums import EMERGENCY_REASONS, SessionEndReason
from backend.core.enums import SessionState as S
from backend.core.errors import InvalidStateTransitionError
from backend.core.money import Money

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ENTRY_PERMITTED_STATES",
    "MANAGING_STATES",
    "PRE_START_STATES",
    "POST_START_STATES",
    "TERMINAL_STATES",
    "SessionControls",
    "ResidualHolding",
    "ObservedExposure",
    "completion_blockers",
    "can_transition",
    "assert_transition",
    "transition_refusal",
    "winding_down",
    "entries_permitted",
    "manages_positions",
]

ALLOWED_TRANSITIONS: dict[S, frozenset[S]] = {
    # -- pre-start -------------------------------------------------------------
    S.DRAFT: frozenset({S.PREFLIGHT, S.COMPLETED}),
    # PREFLIGHT: preflight is being evaluated (transient, system only).
    S.PREFLIGHT: frozenset({S.READY, S.BLOCKED, S.DRAFT, S.COMPLETED}),
    S.READY: frozenset({S.DRAFT, S.PREFLIGHT, S.BLOCKED, S.RECONCILING, S.COMPLETED}),
    # BLOCKED pre-start: preflight blockers. Post-start: a runtime blocker
    # (connection/reauth, stale data or valuation, lease lost, unresolved
    # ownership) blocks new exposure; known positions remain managed.
    S.BLOCKED: frozenset({S.DRAFT, S.PREFLIGHT, S.RECONCILING, S.STOPPING, S.EXIT_PENDING, S.COMPLETED}),
    # -- post-start ------------------------------------------------------------
    # RECONCILING: local vs broker comparison (startup, reconnect, UNKNOWN
    # outcome, ownership change, discrepancy, final verification). No entries.
    S.RECONCILING: frozenset(
        {S.RUNNING, S.PAUSED_ENTRIES, S.STOPPING, S.EXIT_PENDING, S.BLOCKED, S.COMPLETED}
    ),
    S.RUNNING: frozenset({S.PAUSED_ENTRIES, S.STOPPING, S.EXIT_PENDING, S.RECONCILING, S.BLOCKED}),
    S.PAUSED_ENTRIES: frozenset({S.RUNNING, S.STOPPING, S.EXIT_PENDING, S.RECONCILING, S.BLOCKED}),
    # STOPPING: latch set; entries blocked; entry orders cancelled; owned
    # exposure being closed. Then verified in RECONCILING.
    S.STOPPING: frozenset({S.RECONCILING, S.EXIT_PENDING}),
    # EXIT_PENDING: an exit could not be completed/verified; retried under the
    # execution policy, supervised beyond the deadline, never reported flat.
    S.EXIT_PENDING: frozenset({S.RECONCILING, S.STOPPING}),
    S.COMPLETED: frozenset(),
}

ENTRY_PERMITTED_STATES: frozenset[S] = frozenset({S.RUNNING})
PRE_START_STATES: frozenset[S] = frozenset({S.DRAFT, S.PREFLIGHT, S.READY})
#: States that only exist after Start (BLOCKED exists on both sides).
POST_START_STATES: frozenset[S] = frozenset(
    {S.RECONCILING, S.RUNNING, S.PAUSED_ENTRIES, S.STOPPING, S.EXIT_PENDING}
)
MANAGING_STATES: frozenset[S] = frozenset(
    {S.BLOCKED, S.RECONCILING, S.RUNNING, S.PAUSED_ENTRIES, S.STOPPING, S.EXIT_PENDING}
)
TERMINAL_STATES: frozenset[S] = frozenset({S.COMPLETED})


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionControls:
    """Desired control state, persisted on ``SessionRecord.controls``.

    * ``started`` - Start succeeded (set once, never cleared).
    * ``entries_paused`` - user pause; reversible only while no latch is set.
    * ``stop_requested`` - wind-down latch; set once, never cleared.
    * ``emergency`` - emergency stop; implies the latch and highest priority.
    """

    started: bool = False
    entries_paused: bool = False
    stop_requested: SessionEndReason | None = None
    stop_requested_at: datetime | None = None
    emergency: bool = False

    def __post_init__(self) -> None:
        if self.emergency and self.stop_requested is None:
            raise ValueError("emergency stop implies the stop latch")
        if self.stop_requested is not None and self.stop_requested_at is None:
            raise ValueError("stop_requested_at is required with stop_requested")
        if self.stop_requested is SessionEndReason.CANCELLED_BEFORE_START and self.started:
            raise ValueError("CANCELLED_BEFORE_START only applies before Start")

    def latch(self, reason: SessionEndReason, at: datetime) -> "SessionControls":
        """Return controls with the latch set. An existing latch is kept (first
        reason wins); emergency can be escalated but never de-escalated."""
        emergency = self.emergency or reason in EMERGENCY_REASONS
        if self.stop_requested is not None:
            return SessionControls(
                started=self.started,
                entries_paused=self.entries_paused,
                stop_requested=self.stop_requested,
                stop_requested_at=self.stop_requested_at,
                emergency=emergency,
            )
        return SessionControls(
            started=self.started,
            entries_paused=self.entries_paused,
            stop_requested=reason,
            stop_requested_at=at,
            emergency=emergency,
        )

    def can_follow(self, previous: "SessionControls") -> bool:
        """True if ``self`` is a legal successor of ``previous`` (latches and
        ``started`` never cleared, emergency never de-escalated, pause only
        lifted while unlatched)."""
        if previous.started and not self.started:
            return False
        if previous.stop_requested is not None and (
            self.stop_requested != previous.stop_requested or self.stop_requested_at != previous.stop_requested_at
        ):
            return False
        if previous.emergency and not self.emergency:
            return False
        if previous.entries_paused and not self.entries_paused and self.stop_requested is not None:
            return False
        return True


@dataclass(frozen=True, slots=True, kw_only=True)
class ResidualHolding:
    """Untradable crypto dust (below the venue minimum) left after flattening.
    It must be valued and disclosed; it never counts towards target achievement."""

    asset: str
    quantity: Decimal
    estimated_value: Money | None  # None = cannot be valued (disclosed as unvalued)
    reason: str  # e.g. "below LOT_SIZE minQty"


@dataclass(frozen=True, slots=True, kw_only=True)
class ObservedExposure:
    """Broker truth from the last reconciliation (desired != observed).

    Counts cover **session-owned** records only, except
    ``unknown_ownership_records`` which counts tagged-but-inconsistent records
    that block entries and completion."""

    as_of: datetime
    snapshot_complete: bool
    owned_open_positions: int
    executable_entry_orders: int  # session-owned working OPEN orders
    unresolved_order_outcomes: int  # outbox intents in UNKNOWN / unacknowledged DISPATCHING
    unknown_ownership_records: int
    residual_holdings: tuple[ResidualHolding, ...] = ()
    stale: bool = False  # True once a fault occurred after ``as_of``
    stale_reason: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "owned_open_positions",
            "executable_entry_orders",
            "unresolved_order_outcomes",
            "unknown_ownership_records",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")

    @property
    def fully_flat(self) -> bool:
        """Flat **and** no residual holdings - the only condition under which
        the UI may say "fully flat"."""
        return not completion_blockers(self) and not self.residual_holdings

    def mark_stale(self, reason: str) -> "ObservedExposure":
        """Keep the last observation but flag it stale (never zero it)."""
        return ObservedExposure(
            as_of=self.as_of,
            snapshot_complete=self.snapshot_complete,
            owned_open_positions=self.owned_open_positions,
            executable_entry_orders=self.executable_entry_orders,
            unresolved_order_outcomes=self.unresolved_order_outcomes,
            unknown_ownership_records=self.unknown_ownership_records,
            residual_holdings=self.residual_holdings,
            stale=True,
            stale_reason=reason,
        )


def completion_blockers(observed: ObservedExposure | None) -> tuple[str, ...]:
    """Machine codes that prevent COMPLETED. Empty means completion is allowed.
    ``None`` (never reconciled) always blocks."""
    if observed is None:
        return ("NOT_RECONCILED",)
    out: list[str] = []
    if observed.stale:
        out.append("OBSERVATION_STALE")
    if not observed.snapshot_complete:
        out.append("SNAPSHOT_INCOMPLETE")
    if observed.owned_open_positions:
        out.append("OWNED_POSITIONS_OPEN")
    if observed.executable_entry_orders:
        out.append("ENTRY_ORDERS_WORKING")
    if observed.unresolved_order_outcomes:
        out.append("UNRESOLVED_ORDER_OUTCOMES")
    if observed.unknown_ownership_records:
        out.append("UNKNOWN_OWNERSHIP")
    return tuple(out)


def transition_refusal(
    current: S,
    new: S,
    *,
    controls: SessionControls,
    observed: ObservedExposure | None = None,
) -> str | None:
    """Return ``None`` if ``current -> new`` is allowed, else a reason string.

    ``controls`` is mandatory (keyword-only) so a caller can never forget the
    latch. ``observed`` is required for ``-> COMPLETED`` after start.
    """
    if new not in ALLOWED_TRANSITIONS[current]:
        return f"{current} -> {new} is not in the transition table"
    latched = controls.stop_requested is not None
    if new in PRE_START_STATES and controls.started:
        return f"{new} is a pre-start state but the session has started"
    if new in POST_START_STATES and not controls.started:
        return f"{new} requires a started session"
    if latched and new in (S.RUNNING, S.PAUSED_ENTRIES, S.BLOCKED, S.DRAFT, S.PREFLIGHT, S.READY):
        return f"stop latch {controls.stop_requested} forbids {new}"
    if new is S.RUNNING and controls.entries_paused:
        return "entries are paused; RUNNING not allowed"
    if new is S.PAUSED_ENTRIES and not controls.entries_paused:
        return "PAUSED_ENTRIES requires entries_paused"
    if new is S.STOPPING and not latched:
        return "STOPPING requires the stop latch"
    if new is S.COMPLETED:
        if not latched:
            return "COMPLETED requires the stop latch"
        if controls.started:
            if current is not S.RECONCILING:
                return "a started session completes only from RECONCILING (verified)"
            blockers = completion_blockers(observed)
            if blockers:
                return "completion blocked: " + ",".join(blockers)
        elif controls.stop_requested is not SessionEndReason.CANCELLED_BEFORE_START:
            return "a session that never started completes only as CANCELLED_BEFORE_START"
    return None


def can_transition(
    current: S, new: S, *, controls: SessionControls, observed: ObservedExposure | None = None
) -> bool:
    return transition_refusal(current, new, controls=controls, observed=observed) is None


def assert_transition(
    current: S, new: S, *, controls: SessionControls, observed: ObservedExposure | None = None
) -> None:
    """Raise :class:`InvalidStateTransitionError` unless the transition is allowed."""
    reason = transition_refusal(current, new, controls=controls, observed=observed)
    if reason is not None:
        raise InvalidStateTransitionError(reason)


def winding_down(controls: SessionControls) -> bool:
    """True once a stop was requested: entries are permanently blocked."""
    return controls.stop_requested is not None


def entries_permitted(state: S, *, controls: SessionControls) -> bool:
    """State-level precondition for new entries (every other gate still applies)."""
    return (
        state in ENTRY_PERMITTED_STATES
        and controls.started
        and controls.stop_requested is None
        and not controls.entries_paused
    )


def manages_positions(state: S) -> bool:
    """Whether the worker must keep managing exits/protection in ``state``."""
    return state in MANAGING_STATES

