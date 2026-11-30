"""Append-only, in-memory session ledger (spec sections 10, 12; v1.3 section 7).

The worker rebuilds it on restart by replaying the persisted ledger entries
(``TradeStore``), so the in-memory form is the single computation path for
charts, totals and target evaluation.

Guarantees:

* session-owned execution deals only (ValueError otherwise);
* idempotent on deal id and on ``(kind, source_id)`` - duplicate deal events
  never duplicate P&L or fees (S6);
* every cost is booked exactly once; realised P&L is price-only (a NET broker
  figure is converted back), costs are separate - so nothing is deducted
  twice;
* deposits / balance changes never enter (no API to book them);
* financing uses the single cumulative-delta rule (``financing_cost_delta``);
* a closing deal that arrives before its opening deal is held and realised
  when the opening deal is booked (out-of-order events);
* corrections are explicit :class:`LedgerAmendment` entries.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from backend.accounting.base import (
    AmendmentKind,
    CostEntry,
    FrozenTarget,
    LedgerAmendment,
    LedgerEntry,
    LedgerEntryKind,
    PositionValuation,
    RealisedTrade,
    SessionEquitySnapshot,
    SessionLedger,
    ValuationModel,
    financing_cost_delta,
)
from backend.brokers.base import DealInfo, InstrumentSpec
from backend.core.enums import CostKind, Ownership
from backend.core.money import ZERO, Money
from backend.risk.base import CurrencyConverter

__all__ = ["InMemorySessionLedger", "PositionResult"]


@dataclass(frozen=True, slots=True)
class PositionResult:
    """Net result of a fully closed session position (wins/losses basis)."""

    position_id: str
    canonical_symbol: str
    closed_at: datetime
    gross_pnl: Money
    costs: Money
    net_pnl: Money


class InMemorySessionLedger(SessionLedger):
    def __init__(
        self,
        *,
        target: FrozenTarget,
        instruments: dict[str, InstrumentSpec],
        valuation: ValuationModel,
        converter: CurrencyConverter,
        clock: Callable[[], datetime],
    ) -> None:
        self._target = target
        self._ccy = target.currency
        self._instruments = instruments
        self._valuation = valuation
        self._converter = converter
        self._clock = clock
        self._entries: list[LedgerEntry] = []
        self._entry_ids: set[str] = set()
        self._opening: dict[str, list[DealInfo]] = defaultdict(list)
        self._open_qty: dict[str, Decimal] = defaultdict(lambda: ZERO)
        self._pending_closes: dict[str, list[DealInfo]] = defaultdict(list)
        self._trades: list[RealisedTrade] = []
        self._results: list[PositionResult] = []
        self._costs: list[CostEntry] = []
        self._amendments: list[LedgerAmendment] = []
        self._planned: dict[str, Money] = {}
        self._valuations: dict[str, PositionValuation] = {}
        self._unresolved = 0
        self._extra_stale: tuple[str, ...] = ()
        self._unvalued_residuals = 0
        self._mtm_as_of: datetime | None = None
        self._margin_used = Money.zero(self._ccy)
        self._residual_dust: Money | None = None

    # ------------------------------------------------------------------ API
    @property
    def target(self) -> FrozenTarget:
        return self._target

    def record_deal(self, deal: DealInfo) -> None:
        if deal.ownership is not Ownership.SESSION_OWNED or deal.session_id != self._target.session_id:
            raise ValueError(f"deal {deal.deal_id} is not owned by session {self._target.session_id}")
        if not deal.status.is_execution:
            raise ValueError(f"deal {deal.deal_id} has status {deal.status}: not an execution")
        if not deal.position_id:
            raise ValueError("session deals must reference a position id")
        entry_id = LedgerEntry.deal_entry_id(deal.deal_id)
        if entry_id in self._entry_ids:
            return  # duplicate event (S6)
        self._append(LedgerEntry(
            entry_id=entry_id, session_id=self._target.session_id, kind=LedgerEntryKind.DEAL,
            recorded_at=self._clock(), occurred_at=deal.executed_at, amount=None, source_ref=deal.deal_id, deal=deal,
        ))
        for cost in self._valuation.costs_from_deal(deal, self._ccy):
            self.record_cost(cost)
        pid = deal.position_id
        if deal.is_closing:
            if not self._opening.get(pid):
                self._pending_closes[pid].append(deal)
                return
            self._realise(deal)
        else:
            self._opening[pid].append(deal)
            self._open_qty[pid] += deal.quantity
            for pending in self._pending_closes.pop(pid, []):
                self._realise(pending)

    def register_planned_risk(self, position_id: str, planned_loss_at_stop: Money) -> None:
        if planned_loss_at_stop.currency != self._ccy:
            raise ValueError("planned risk must be in the account currency")
        self._planned[position_id] = planned_loss_at_stop

    def record_cost(self, cost: CostEntry) -> None:
        if cost.amount.currency != self._ccy:
            raise ValueError("costs must be in the account currency")
        entry_id = LedgerEntry.cost_entry_id(cost.kind, cost.source_id)
        if entry_id in self._entry_ids:
            return
        self._append(LedgerEntry(
            entry_id=entry_id, session_id=self._target.session_id, kind=LedgerEntryKind.COST,
            recorded_at=self._clock(), occurred_at=cost.occurred_at, amount=-cost.amount, source_ref=cost.source_id,
            cost=cost,
        ))
        self._costs.append(cost)

    def valuation_costs(self, deal: DealInfo) -> Sequence[CostEntry]:
        """The cost entries the valuation model derives from ``deal`` (already
        booked by :meth:`record_deal`; exposed so the caller can persist them)."""
        return self._valuation.costs_from_deal(deal, self._ccy)

    def book_financing(self, position_id: str, reported_cumulative: Money, as_of: datetime) -> CostEntry | None:
        """Apply the single financing rule (revision 3.1)."""
        booked = sum(
            (c.amount for c in self._costs if c.kind is CostKind.FINANCING and c.position_id == position_id),
            Money.zero(self._ccy),
        )
        cost = financing_cost_delta(
            position_id=position_id, reported_cumulative=reported_cumulative, booked_total=booked, as_of=as_of
        )
        if cost is not None:
            self.record_cost(cost)
        return cost

    def mark_to_market(
        self,
        valuations: Sequence[PositionValuation],
        as_of: datetime,
        *,
        unresolved_order_outcomes: int,
        extra_stale_reasons: tuple[str, ...] = (),
        unvalued_residuals: int = 0,
    ) -> None:
        self._valuations = {v.position_id: v for v in valuations if v.position_id in self._open_ids()}
        self._unresolved = unresolved_order_outcomes
        self._extra_stale = tuple(extra_stale_reasons)
        self._unvalued_residuals = unvalued_residuals
        self._mtm_as_of = as_of

    def set_margin_used(self, margin: Money) -> None:
        """Informational broker margin reserved by session positions (not an expense)."""
        if margin.currency != self._ccy:
            raise ValueError("margin must be in the account currency")
        self._margin_used = margin

    def set_residual_dust(self, value: Money | None) -> None:
        self._residual_dust = value

    def snapshot(self, as_of: datetime) -> SessionEquitySnapshot:
        zero = Money.zero(self._ccy)
        open_ids = self._open_ids()
        stale_reasons: list[str] = list(self._extra_stale)
        unrealized = zero
        notional = zero
        exit_costs = zero
        oldest: datetime | None = None
        for pid in sorted(open_ids):
            v = self._valuations.get(pid)
            if v is None:
                stale_reasons.append(f"NO_VALUATION:{pid}")
                continue
            if v.stale:
                stale_reasons.append(v.stale_reason or f"STALE:{pid}")
            unrealized += v.unrealized_pnl
            notional += v.notional_exposure
            if v.estimated_exit_cost is None:
                stale_reasons.append(f"EXIT_COST_UNKNOWN:{pid}")
            else:
                exit_costs += v.estimated_exit_cost
            ts = v.quote_received_at or v.as_of
            oldest = ts if oldest is None or ts < oldest else oldest
        realised = sum((t.gross_pnl for t in self._trades), zero)
        unattributed = sum((c.amount for c in self._costs if not c.included_in_pnl), zero)
        unattributed -= sum((a.amount for a in self._amendments), zero)
        fees = sum((c.amount for c in self._costs if c.kind is not CostKind.FINANCING), zero)
        fees -= sum((a.amount for a in self._amendments if a.kind is AmendmentKind.LATE_FEE), zero)
        financing = sum((c.amount for c in self._costs if c.kind is CostKind.FINANCING), zero)
        financing -= sum((a.amount for a in self._amendments if a.kind is AmendmentKind.LATE_FINANCING), zero)
        planned = sum((self._planned[p] for p in open_ids if p in self._planned), zero)
        wins = sum(1 for r in self._results if r.net_pnl.amount > 0)
        losses = sum(1 for r in self._results if r.net_pnl.amount < 0)
        return SessionEquitySnapshot(
            session_id=self._target.session_id,
            currency=self._ccy,
            as_of=as_of,
            allocation=self._target.allocation,
            realised_pnl=realised,
            unrealized_pnl=unrealized,
            unattributed_costs=unattributed,
            fees_total=fees,
            financing_total=financing,
            margin_used=self._margin_used if open_ids else zero,
            notional_exposure=notional,
            estimated_exit_costs=exit_costs,
            planned_stop_risk=planned,
            open_positions=len(open_ids),
            closed_trades=len(self._results),
            wins=wins,
            losses=losses,
            all_realised_confirmed=all(t.confirmed_by_broker for t in self._trades),
            stale=bool(stale_reasons),
            stale_reasons=tuple(stale_reasons),
            valuation_as_of=oldest,
            residual_dust_value=self._residual_dust,
            unresolved_order_outcomes=self._unresolved,
            unvalued_residuals=self._unvalued_residuals,
        )

    def realised_trades(self) -> Sequence[RealisedTrade]:
        return tuple(self._trades)

    def position_results(self) -> Sequence[PositionResult]:
        return tuple(self._results)

    def record_amendment(self, amendment: LedgerAmendment) -> bool:
        if amendment.session_id != self._target.session_id:
            raise ValueError("amendment belongs to another session")
        entry_id = f"amend:{amendment.amendment_id}"
        if entry_id in self._entry_ids:
            return False
        self._append(LedgerEntry(
            entry_id=entry_id, session_id=self._target.session_id, kind=LedgerEntryKind.AMENDMENT,
            recorded_at=amendment.recorded_at, occurred_at=amendment.occurred_at, amount=amendment.amount,
            source_ref=amendment.source_id,
        ))
        self._amendments.append(amendment)
        return True

    def entries(self) -> Sequence[LedgerEntry]:
        return tuple(self._entries)

    def open_position_ids(self) -> frozenset[str]:
        return frozenset(self._open_ids())

    def open_quantity(self, position_id: str) -> Decimal:
        return self._open_qty.get(position_id, ZERO)

    # ------------------------------------------------------------ internals
    def _append(self, entry: LedgerEntry) -> None:
        self._entries.append(entry)
        self._entry_ids.add(entry.entry_id)

    def _open_ids(self) -> set[str]:
        return {pid for pid, q in self._open_qty.items() if q > 0}

    def _realise(self, deal: DealInfo) -> None:
        pid = deal.position_id or ""
        spec = self._instruments.get(deal.instrument_id)
        if spec is None:
            raise ValueError(f"unknown instrument {deal.instrument_id} for deal {deal.deal_id}")
        trade = self._valuation.realise(self._opening[pid], deal, spec, self._ccy, self._converter)
        self._trades.append(trade)
        self._open_qty[pid] -= deal.quantity
        if self._open_qty[pid] <= 0:
            self._open_qty[pid] = ZERO
            self._planned.pop(pid, None)
            self._valuations.pop(pid, None)
            gross = sum((t.gross_pnl for t in self._trades if t.position_id == pid), Money.zero(self._ccy))
            costs = sum((c.amount for c in self._costs if c.position_id == pid and not c.included_in_pnl),
                        Money.zero(self._ccy))
            self._results.append(PositionResult(
                position_id=pid, canonical_symbol=deal.canonical_symbol, closed_at=deal.executed_at,
                gross_pnl=gross, costs=costs, net_pnl=gross - costs,
            ))
