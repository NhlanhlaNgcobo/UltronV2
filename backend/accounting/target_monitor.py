"""Target monitoring (spec section 1; acceptance tests 5, 25; v1.3 S9).

The 10 + 100 = 110 target is a **stopping rule**, not an expected return,
and it never changes sizing. :class:`TargetMonitor` remembers whether the
target was ever triggered (persisted by the session engine) so a flat
session that fell short after a trigger is reported
``TRIGGERED_BUT_NOT_ACHIEVED`` - never achieved.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from backend.accounting.base import (
    FrozenTarget,
    SessionEquitySnapshot,
    TargetEvaluation,
    evaluate_target,
    target_blocks_entries,
    target_latch_required,
)
from backend.core.money import Money

__all__ = ["TargetMonitor", "freeze_target", "TargetCheck"]


def freeze_target(
    *, session_id: str, currency: str, allocation: Money, target_net_profit: Money, maximum_session_loss: Money,
    frozen_at: datetime,
) -> FrozenTarget:
    """Freeze the target in the broker account currency at Start."""
    return FrozenTarget(
        session_id=session_id,
        currency=currency,
        allocation=allocation,
        target_net_profit=target_net_profit,
        required_ending_equity=allocation + target_net_profit,
        maximum_session_loss=maximum_session_loss,
        frozen_at=frozen_at,
    )


@dataclass(frozen=True, slots=True)
class TargetCheck:
    evaluation: TargetEvaluation
    latch_target: bool  # latch TARGET_TRIGGERED now (before issuing exits)
    block_entries: bool  # results unresolved -> no new entries this cycle
    max_loss_breached: bool  # equity at/below the loss floor -> latch MAX_LOSS


@dataclass
class TargetMonitor:
    target: FrozenTarget
    triggered: bool = False
    history: list[TargetEvaluation] = field(default_factory=list)

    def check(self, snapshot: SessionEquitySnapshot) -> TargetCheck:
        ev = evaluate_target(snapshot, self.target, self.triggered)
        latch = target_latch_required(ev) and not self.triggered
        if target_latch_required(ev):
            self.triggered = True
        loss_breach = (not snapshot.stale) and snapshot.equity <= self.target.loss_floor_equity
        self.history.append(ev)
        return TargetCheck(
            evaluation=ev, latch_target=latch, block_entries=target_blocks_entries(ev), max_loss_breached=loss_breach
        )
