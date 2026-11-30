"""Shared accounting interface (spec sections 1, 10, 12).

Adapter/market-specific :class:`ValuationModel` implementations
(``accounting/forex.py`` for margined FX, ``accounting/spot.py`` for crypto
spot) feed one :class:`SessionLedger` per session. The ledger produces
:class:`SessionEquitySnapshot` and the target monitor evaluates it.

Session equity (spec section 12)::

    equity = initial allocation
           + realised trading P&L          (session-owned deals only)
           + estimated executable unrealised P&L (correct close side)
           - attributed costs not already included in the above

Invariants (acceptance tests 5-8, 10, 19, 25):

* Target frozen in the account currency at session start; display
  conversions are labelled and never move the target.
* Spread is never deducted separately: fills already include it and
  unrealised P&L uses the executable close side (long->bid, short->ask).
* Commission/financing are deducted once: if a broker P&L figure is NET, the
  cost entries it already includes are flagged ``included_in_pnl=True``.
* Margin is not an expense and notional is not cash spent.
* Deposits, transfers, bonuses and unrelated positions never touch session P&L.
* ``ACHIEVED`` requires a flat session whose *realised*, broker-confirmed
  equity meets the target; estimates alone give ``REACHED_ESTIMATED``.

v1.3 section 7 additions:

* **Append-only ledger.** Every booking is a :class:`LedgerEntry` with a
  unique ``entry_id`` derived from the provider record (deal id, cost source
  id, amendment id). Nothing is updated or deleted; corrections are explicit
  :class:`LedgerAmendment` entries. Duplicate deal/cost events are no-ops
  (v1.3 scenario S6). The ledger is reconciled to provider records.
* **Separate figures:** realised P&L, executable unrealised P&L, *estimated*
  exit costs (closing commission/fees not yet charged) and *settled* fees are
  separate fields; equity deducts estimated exit costs so a target is never
  triggered on a figure that ignores the cost of getting out.
* **Margin** is reserved collateral (informational), never spending.
* **Staleness:** a snapshot built from a stale quote or a stale/missing
  conversion rate is ``stale=True``; the UI shows it as stale, the target is
  never triggered or confirmed from it, and the remaining loss allowance is
  zero (entries blocked) until fresh valuation returns.
* **Residual crypto dust** is valued separately (``residual_dust_value``),
  disclosed, and never counts towards achievement.
* **Financing (revision 3.1, one rule for every adapter).** Brokers report
  financing *cumulatively* on the position (``PositionInfo.accrued_financing``,
  signed as a *charge* like every adapter-normalised cost: positive = cost to
  the account, negative = credit; cTrader ``swap`` is negated by the adapter). A ``FINANCING_CHARGED`` event, a reconciliation
  snapshot or the paper simulator's rollover only *report* the new
  cumulative figure; the ledger books the **delta** against the financing
  already booked for that position with :func:`financing_cost_delta`
  (``CostKind.FINANCING``, ``source_id = "fin:<position_id>:<cumulative>:<as_of>"``).
  A zero delta books nothing, so duplicates and replays are no-ops. At a full
  close the final cumulative is the closing deal's
  ``closed_portion_financing`` (informational, never booked directly).
  ``DealInfo.financing`` is booked as-is only when a venue charges financing
  per deal (it is then excluded from the cumulative figure by the adapter).
* **Target latch (revision 3.1).** While a session runs, the engine latches
  ``TARGET_TRIGGERED`` whenever :func:`target_latch_required` is True - on
  ``REACHED_ESTIMATED`` *or* ``ACHIEVED`` (a broker TP or a gap can take the
  session flat above target without an estimated crossing) - and blocks new
  entries while :func:`target_blocks_entries` (``UNRESOLVED``).
* **Outcome** (:func:`classify_outcome`) is decided from reconciled results;
  a later fee becomes an auditable :class:`LedgerAmendment` and may change
  the reported outcome through :func:`amend_report`.
"""

from __future__ import annotations

import abc
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


from backend.brokers.base import DealInfo, InstrumentSpec, PositionInfo, Quote
from backend.core.enums import CostKind, Direction, MarketType, SessionEndReason, SessionOutcome, TargetStatus
from backend.core.money import Money
from backend.risk.base import CurrencyConverter

__all__ = [
    "LabelledConversion",
    "FrozenTarget",
    "CostEntry",
    "RealisedTrade",
    "PositionValuation",
    "SessionEquitySnapshot",
    "TargetEvaluation",
    "evaluate_target",
    "target_latch_required",
    "target_blocks_entries",
    "financing_cost_delta",
    "FINANCING_SOURCE_PREFIX",
    "ValuationModel",
    "SessionLedger",
    "LedgerEntryKind",
    "LedgerEntry",
    "AmendmentKind",
    "LedgerAmendment",
    "classify_outcome",
    "SessionReport",
    "ReportAmendment",
    "amend_report",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class LabelledConversion:
    """An informational conversion of an account-currency amount for display
    (e.g. ZAR account shown in USD). Never used for target evaluation."""

    display_currency: str
    rate: Decimal
    as_of: datetime
    label: str  # e.g. "approx. USD at 18.21 ZAR/USD, 2026-11-27 10:00 UTC"


@dataclass(frozen=True, slots=True, kw_only=True)
class FrozenTarget:
    """Target frozen at session start in the broker account currency."""

    session_id: str
    currency: str
    allocation: Money
    target_net_profit: Money
    required_ending_equity: Money
    maximum_session_loss: Money
    frozen_at: datetime

    def __post_init__(self) -> None:
        for m in (self.allocation, self.target_net_profit, self.required_ending_equity, self.maximum_session_loss):
            if m.currency != self.currency:
                raise ValueError("all target amounts must be in the account currency")
        if self.required_ending_equity.amount != self.allocation.amount + self.target_net_profit.amount:
            raise ValueError("required_ending_equity must equal allocation + target_net_profit")

    @property
    def loss_floor_equity(self) -> Money:
        """Equity at which the max-session-loss stop triggers."""
        return self.allocation - self.maximum_session_loss


@dataclass(frozen=True, slots=True, kw_only=True)
class CostEntry:
    """An attributed cost. ``amount`` is positive for a charge, negative for a
    rebate/credit (e.g. positive swap). ``included_in_pnl`` marks costs already
    reflected in a realised/unrealised P&L figure so they are not deducted twice."""

    kind: CostKind
    amount: Money
    occurred_at: datetime
    position_id: str | None
    source_id: str  # deal id / event id; idempotency key per (kind, source_id)
    included_in_pnl: bool
    estimated: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class RealisedTrade:
    """A closed (or partially closed) session-owned position."""

    position_id: str
    canonical_symbol: str
    direction: Direction
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    opened_at: datetime
    closed_at: datetime
    gross_pnl: Money  # price P&L in account currency, before costs
    costs: tuple[CostEntry, ...]
    net_pnl: Money  # gross - costs not already included
    confirmed_by_broker: bool  # paper venue counts as confirmed by the simulator


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionValuation:
    """Estimated executable liquidation value of an open position."""

    position_id: str
    canonical_symbol: str
    direction: Direction
    quantity: Decimal
    entry_price: Decimal
    executable_close_price: Decimal  # bid for long, ask for short
    unrealized_pnl: Money  # account currency, before unattributed costs
    notional_exposure: Money  # account currency; NOT cash spent
    conversion_ref: tuple[str, ...]
    as_of: datetime
    pips: Decimal | None = None  # informational only; money is primary
    #: Revision 3.1: inputs the ledger needs for staleness and exit costs.
    quote_time: datetime | None = None  # source (event) timestamp of the quote used
    quote_received_at: datetime | None = None
    stale: bool = False  # quote or conversion rate stale/missing at as_of
    stale_reason: str | None = None  # e.g. "QUOTE_STALE:EURUSD", "CONVERSION_STALE:EURUSD->ZAR"
    #: Closing commission (incl. per-fill minimum) + conversion fee to exit now,
    #: rounded up; None = unknown (the snapshot is then stale).
    estimated_exit_cost: Money | None = None

    def __post_init__(self) -> None:
        if self.stale != (self.stale_reason is not None):
            raise ValueError("stale valuations carry exactly one stale_reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionEquitySnapshot:
    """Session economic equity, kept separate from broker equity (spec section 10)."""

    session_id: str
    currency: str
    as_of: datetime
    allocation: Money
    realised_pnl: Money  # net of included costs
    unrealized_pnl: Money  # executable estimate
    unattributed_costs: Money  # costs not already included in either P&L
    fees_total: Money  # all commissions/fees (display "Fees"), included or not
    financing_total: Money
    margin_used: Money  # reserved collateral, informational: not an expense
    notional_exposure: Money  # informational: not cash spent
    #: Estimated cost to close the open positions (closing commission/fees,
    #: conversion) not yet charged. Deducted from ``equity``.
    estimated_exit_costs: Money
    # Sum over OPEN session positions of the planned loss at the stop as sized
    # (SizingDecision.planned_loss_at_stop, measured from entry incl. exit
    # costs/slippage). Deliberately conservative: it is not reduced by
    # unrealised gains and overlaps any unrealised loss already in equity.
    planned_stop_risk: Money
    open_positions: int
    closed_trades: int
    wins: int
    losses: int
    all_realised_confirmed: bool
    #: True when any input (quote, conversion rate, account figure) was stale or
    #: missing; the UI must show the figures as stale, never as fresh exact values.
    stale: bool = False
    stale_reasons: tuple[str, ...] = ()
    valuation_as_of: datetime | None = None  # oldest input timestamp used
    #: Valued untradable crypto dust (residual exposure); excluded from achievement.
    residual_dust_value: Money | None = None
    #: Outbox intents whose broker outcome is still UNKNOWN; blocks confirmation.
    unresolved_order_outcomes: int = 0
    #: Residual holdings (crypto dust) that could not be valued; blocks ACHIEVED.
    unvalued_residuals: int = 0

    def __post_init__(self) -> None:
        if self.stale and not self.stale_reasons:
            raise ValueError("a stale snapshot must say why")
        for m in (
            self.allocation, self.realised_pnl, self.unrealized_pnl, self.unattributed_costs, self.fees_total,
            self.financing_total, self.margin_used, self.notional_exposure, self.estimated_exit_costs,
            self.planned_stop_risk,
        ):
            if m.currency != self.currency:
                raise ValueError("all snapshot amounts must be in the session currency")

    @property
    def equity(self) -> Money:
        """Session economic equity (estimate while positions are open)."""
        return (
            self.allocation
            + self.realised_pnl
            + self.unrealized_pnl
            - self.unattributed_costs
            - self.estimated_exit_costs
        )

    @property
    def realised_equity(self) -> Money:
        """Allocation + realised net results only (no estimates, no dust)."""
        return self.allocation + self.realised_pnl - self.unattributed_costs

    @property
    def net_profit(self) -> Money:
        return self.equity - self.allocation

    @property
    def is_flat(self) -> bool:
        return self.open_positions == 0


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetEvaluation:
    status: TargetStatus
    required_ending_equity: Money
    equity: Money
    shortfall: Money  # max(required - equity, 0)
    evaluated_at: datetime


def evaluate_target(
    snapshot: SessionEquitySnapshot, target: FrozenTarget, previously_triggered: bool
) -> TargetEvaluation:
    """Classify target progress (acceptance tests 5, 25; v1.3 scenario S9).

    * ``stale`` snapshot -> ``UNRESOLVED`` (never triggers, never confirms);
    * open positions and estimated equity (after estimated exit costs) >=
      required -> ``REACHED_ESTIMATED`` (the engine latches
      ``TARGET_TRIGGERED`` and closes);
    * flat, all realised results broker-confirmed, no unresolved order
      outcomes: realised equity (dust excluded) >= required -> ``ACHIEVED``;
      below required after a trigger -> ``TRIGGERED_BUT_NOT_ACHIEVED``;
      otherwise ``NOT_REACHED``;
    * flat but unconfirmed / unresolved outcomes / unvalued residual
      holdings -> ``UNRESOLVED`` (revision 3.1: never report achievement while
      executable value is unresolved).
    """
    if snapshot.currency != target.currency:
        raise ValueError("snapshot and target currencies differ")
    required = target.required_ending_equity
    flat = snapshot.is_flat
    equity = snapshot.realised_equity if flat else snapshot.equity
    shortfall_amt = max(required.amount - equity.amount, Decimal(0))
    reached = equity >= required
    if snapshot.stale:
        status = TargetStatus.UNRESOLVED
    elif flat:
        if (
            not snapshot.all_realised_confirmed
            or snapshot.unresolved_order_outcomes
            or snapshot.unvalued_residuals
        ):
            status = TargetStatus.UNRESOLVED
        elif reached:
            status = TargetStatus.ACHIEVED
        elif previously_triggered:
            status = TargetStatus.TRIGGERED_BUT_NOT_ACHIEVED
        else:
            status = TargetStatus.NOT_REACHED
    elif reached:
        status = TargetStatus.REACHED_ESTIMATED
    else:
        status = TargetStatus.NOT_REACHED
    return TargetEvaluation(
        status=status,
        required_ending_equity=required,
        equity=equity,
        shortfall=Money(shortfall_amt, target.currency),
        evaluated_at=snapshot.as_of,
    )


def target_latch_required(evaluation: TargetEvaluation) -> bool:
    """True when a running session must latch ``TARGET_TRIGGERED`` now
    (before issuing exits): an estimated crossing, or flat and achieved."""
    return evaluation.status in (TargetStatus.REACHED_ESTIMATED, TargetStatus.ACHIEVED)


def target_blocks_entries(evaluation: TargetEvaluation) -> bool:
    """True when new entries must wait (results not yet resolved/confirmed)."""
    return evaluation.status is TargetStatus.UNRESOLVED


FINANCING_SOURCE_PREFIX = "fin:"


def financing_cost_delta(
    *, position_id: str, reported_cumulative: Money, booked_total: Money, as_of: datetime
) -> "CostEntry | None":
    """The single financing booking rule (module docstring). Both figures are
    signed as charges (positive = cost): ``reported_cumulative`` is the
    position's cumulative financing, ``booked_total`` the sum of financing
    CostEntry amounts already booked for this position. Returns None when
    nothing new was charged or credited."""
    if reported_cumulative.currency != booked_total.currency:
        raise ValueError("financing figures must be in the account currency")
    delta = reported_cumulative - booked_total
    if delta.amount == 0:
        return None
    return CostEntry(
        kind=CostKind.FINANCING,
        amount=delta,
        occurred_at=as_of,
        position_id=position_id,
        source_id=f"{FINANCING_SOURCE_PREFIX}{position_id}:{reported_cumulative.amount}:{as_of.isoformat()}",
        included_in_pnl=False,
    )


class ValuationModel(abc.ABC):
    """Market/adapter-specific valuation feeding the shared ledger. The spot
    model must never be applied to margined forex (spec section 2)."""

    market_type: MarketType

    @abc.abstractmethod
    def value_position(
        self,
        position: PositionInfo,
        instrument: InstrumentSpec,
        quote: Quote,
        account_currency: str,
        converter: CurrencyConverter,
        as_of: datetime,
    ) -> PositionValuation:
        """Executable liquidation estimate using the correct close side."""

    @abc.abstractmethod
    def realise(
        self,
        opening_deals: Sequence[DealInfo],
        closing_deal: DealInfo,
        instrument: InstrumentSpec,
        account_currency: str,
        converter: CurrencyConverter,
    ) -> RealisedTrade:
        """Realised result of a close. Prefer broker-reported figures (respecting
        ``pnl_basis``) and the broker's execution-time conversion rate; fall back
        to computed values only when the broker does not report them."""

    @abc.abstractmethod
    def costs_from_deal(self, deal: DealInfo, account_currency: str) -> Sequence[CostEntry]:
        """Extract commission/financing/conversion costs from a deal."""


class SessionLedger(abc.ABC):
    """Per-session ledger over session-owned deals/positions only."""

    @property
    @abc.abstractmethod
    def target(self) -> FrozenTarget: ...

    @abc.abstractmethod
    def record_deal(self, deal: DealInfo) -> None:
        """Record a session-owned deal. Raises ValueError for non-session-owned
        deals and for deals whose ``status`` is not an execution (REJECTED /
        ERROR deals are never fills). Idempotent on ``deal_id``."""

    @abc.abstractmethod
    def register_planned_risk(self, position_id: str, planned_loss_at_stop: Money) -> None:
        """Record the sized planned loss at stop for an open session position
        (replaced on re-protection; dropped automatically when the position is
        fully closed). Feeds ``SessionEquitySnapshot.planned_stop_risk``."""

    @abc.abstractmethod
    def record_cost(self, cost: CostEntry) -> None:
        """Record a cost (e.g. financing charged while EXIT_PENDING, acceptance
        test 19). Idempotent on ``(kind, source_id)``."""

    @abc.abstractmethod
    def mark_to_market(
        self,
        valuations: Sequence[PositionValuation],
        as_of: datetime,
        *,
        unresolved_order_outcomes: int,
        extra_stale_reasons: tuple[str, ...] = (),
        unvalued_residuals: int = 0,
    ) -> None:
        """Replace the unrealised estimates for currently open positions.

        The next :meth:`snapshot` is ``stale`` when any valuation is stale, any
        open position has no valuation or no ``estimated_exit_cost``, or
        ``extra_stale_reasons`` is non-empty (e.g. ``ACCOUNT_SNAPSHOT_STALE``);
        ``stale_reasons`` lists them all. ``estimated_exit_costs`` is the sum of
        ``estimated_exit_cost``. ``unresolved_order_outcomes`` (outbox count of
        UNRESOLVED_INTENT_STATUSES) is mandatory so it cannot be forgotten."""

    @abc.abstractmethod
    def snapshot(self, as_of: datetime) -> SessionEquitySnapshot: ...

    @abc.abstractmethod
    def realised_trades(self) -> Sequence[RealisedTrade]: ...

    @abc.abstractmethod
    def record_amendment(self, amendment: "LedgerAmendment") -> bool:
        """Append an explicit amendment (late fee/financing, broker
        correction). Idempotent on ``amendment_id``; returns False if already
        recorded. Allowed after COMPLETED (post-completion fee amendment)."""

    @abc.abstractmethod
    def entries(self) -> Sequence["LedgerEntry"]:
        """The append-only entry log, in booking order (charts and totals
        derive from this same log, v1.3 section 9)."""

    def remaining_loss_allowance(self, as_of: datetime, *, pending_reservations: Money) -> Money:
        """Loss budget still available for a **new** trade (spec sections 10,
        11 step 6; v1.3 section 7)::

            max(0, equity - loss_floor
                   - planned_stop_risk of open positions
                   - planned loss of outstanding (pending) order reservations)

        ``pending_reservations`` is mandatory (keyword-only) so a caller cannot
        forget outstanding orders. The atomic check-and-reserve itself happens
        in the execution layer's ``RiskReservationBook`` (two simultaneous
        signals cannot both consume the same allowance, v1.3 scenario S1).
        A **stale** snapshot yields zero (entries blocked). Stops are loss
        triggers, not caps: gaps beyond the slippage allowance can exceed it.
        """
        snap = self.snapshot(as_of)
        if snap.stale:
            return Money.zero(snap.currency)
        remaining = snap.equity - self.target.loss_floor_equity - snap.planned_stop_risk - pending_reservations
        return remaining if not remaining.is_negative() else Money.zero(remaining.currency)


# ---------------------------------------------------------------------------
# Append-only ledger entries and amendments (v1.3 section 7)
# ---------------------------------------------------------------------------


class LedgerEntryKind(StrEnum):
    DEAL = "DEAL"  # session-owned execution (entry_id = "deal:<provider deal id>")
    COST = "COST"  # entry_id = "cost:<kind>:<source_id>"
    AMENDMENT = "AMENDMENT"  # entry_id = "amend:<amendment_id>"


@dataclass(frozen=True, slots=True, kw_only=True)
class LedgerEntry:
    """One immutable booking. ``entry_id`` is unique per session; re-booking
    the same id is a no-op (duplicate deal events, S6)."""

    entry_id: str
    session_id: str
    kind: LedgerEntryKind
    recorded_at: datetime
    occurred_at: datetime
    amount: Money | None  # signed P&L effect in account currency (None for a deal booked via valuation)
    source_ref: str  # provider deal id / cost source id / amendment id
    deal: DealInfo | None = None
    cost: CostEntry | None = None

    @staticmethod
    def deal_entry_id(deal_id: str) -> str:
        return f"deal:{deal_id}"

    @staticmethod
    def cost_entry_id(kind: CostKind, source_id: str) -> str:
        return f"cost:{kind}:{source_id}"


class AmendmentKind(StrEnum):
    LATE_FEE = "LATE_FEE"
    LATE_FINANCING = "LATE_FINANCING"
    BROKER_CORRECTION = "BROKER_CORRECTION"
    CONVERSION_CORRECTION = "CONVERSION_CORRECTION"


@dataclass(frozen=True, slots=True, kw_only=True)
class LedgerAmendment:
    """Explicit, auditable correction. ``amount`` is the signed equity effect
    (negative = reduces session equity, e.g. a late commission)."""

    amendment_id: str
    session_id: str
    kind: AmendmentKind
    amount: Money
    source_id: str  # provider record that caused it
    reason: str
    recorded_at: datetime
    occurred_at: datetime
    actor: str = "system"


def classify_outcome(
    stop_reason: SessionEndReason, evaluation: TargetEvaluation, *, target_triggered: bool
) -> SessionOutcome:
    """Final outcome from the latch reason and the reconciled target evaluation.
    Achievement is decided only by ``evaluation.status is ACHIEVED``, whatever
    the latch reason (a deadline stop that happens to end above target is
    still TARGET_ACHIEVED; a trigger that falls short is
    TARGET_TRIGGERED_BUT_NOT_ACHIEVED)."""
    if evaluation.status is TargetStatus.UNRESOLVED:
        raise ValueError("cannot classify an outcome from an UNRESOLVED evaluation")
    if evaluation.status is TargetStatus.ACHIEVED:
        return SessionOutcome.TARGET_ACHIEVED
    return _not_achieved_outcome(stop_reason, target_triggered)


_REASON_OUTCOME: dict[SessionEndReason, SessionOutcome] = {
    SessionEndReason.MAX_LOSS_REACHED: SessionOutcome.MAX_LOSS_REACHED,
    SessionEndReason.DEADLINE_REACHED: SessionOutcome.DEADLINE_REACHED,
    SessionEndReason.USER_STOPPED: SessionOutcome.USER_STOPPED,
    SessionEndReason.EMERGENCY_STOP: SessionOutcome.EMERGENCY_STOPPED,
    SessionEndReason.PROTECTION_FAILURE: SessionOutcome.EMERGENCY_STOPPED,
    SessionEndReason.FATAL_ERROR: SessionOutcome.FATAL_ERROR_FLATTENED,
    SessionEndReason.CANCELLED_BEFORE_START: SessionOutcome.CANCELLED_BEFORE_START,
}


def _not_achieved_outcome(stop_reason: SessionEndReason, target_triggered: bool) -> SessionOutcome:
    if target_triggered or stop_reason is SessionEndReason.TARGET_TRIGGERED:
        return SessionOutcome.TARGET_TRIGGERED_BUT_NOT_ACHIEVED
    return _REASON_OUTCOME[stop_reason]


@dataclass(frozen=True, slots=True, kw_only=True)
class ReportAmendment:
    amendment: LedgerAmendment
    previous_outcome: SessionOutcome
    new_outcome: SessionOutcome
    previous_equity: Money
    new_equity: Money


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionReport:
    """Final session report. ``residual_dust_value`` is disclosed separately
    and never counted towards the result."""

    session_id: str
    stop_reason: SessionEndReason
    target_triggered: bool
    outcome: SessionOutcome
    final_equity: Money  # realised equity after all amendments
    required_ending_equity: Money
    completed_at: datetime
    residual_dust_value: Money | None = None
    amendments: tuple[ReportAmendment, ...] = ()


def amend_report(report: SessionReport, amendment: LedgerAmendment) -> SessionReport:
    """Apply a post-completion amendment and re-derive the outcome. The
    original outcome stays visible in ``amendments`` (auditable)."""
    if amendment.session_id != report.session_id:
        raise ValueError("amendment belongs to another session")
    if any(a.amendment.amendment_id == amendment.amendment_id for a in report.amendments):
        return report  # idempotent
    new_equity = report.final_equity + amendment.amount
    if report.outcome is SessionOutcome.CANCELLED_BEFORE_START:
        new_outcome = report.outcome
    elif new_equity >= report.required_ending_equity:
        new_outcome = SessionOutcome.TARGET_ACHIEVED
    else:
        new_outcome = _not_achieved_outcome(report.stop_reason, report.target_triggered)
    record = ReportAmendment(
        amendment=amendment,
        previous_outcome=report.outcome,
        new_outcome=new_outcome,
        previous_equity=report.final_equity,
        new_equity=new_equity,
    )
    return SessionReport(
        session_id=report.session_id,
        stop_reason=report.stop_reason,
        target_triggered=report.target_triggered,
        outcome=new_outcome,
        final_equity=new_equity,
        required_ending_equity=report.required_ending_equity,
        completed_at=report.completed_at,
        residual_dust_value=report.residual_dust_value,
        amendments=report.amendments + (record,),
    )
