"""Performance statistics from the ledger (v1.3 section 9).

Charts, totals and these statistics all derive from the same ledger. A rate
whose denominator is zero is ``None`` - never a fabricated percentage.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from backend.accounting.ledger import PositionResult
from backend.core.money import Money

__all__ = ["PerformanceFigures", "compute_performance"]


@dataclass(frozen=True, slots=True)
class PerformanceFigures:
    currency: str
    sample_size: int
    wins: int
    losses: int
    win_rate: Decimal | None
    net_expectancy: Money | None
    average_win: Money | None
    average_loss: Money | None
    profit_factor: Decimal | None
    max_drawdown: Money
    max_drawdown_fraction: Decimal | None
    net_pnl: Money


def compute_performance(results: Sequence[PositionResult], allocation: Money) -> PerformanceFigures:
    ccy = allocation.currency
    zero = Money.zero(ccy)
    n = len(results)
    win_list = [r.net_pnl for r in results if r.net_pnl.amount > 0]
    loss_list = [r.net_pnl for r in results if r.net_pnl.amount < 0]
    net = sum((r.net_pnl for r in results), zero)
    gross_win = sum(win_list, zero)
    gross_loss = sum(loss_list, zero)
    # drawdown over the realised equity path
    equity = allocation
    peak = allocation
    max_dd = zero
    max_dd_frac: Decimal | None = None
    for r in sorted(results, key=lambda x: x.closed_at):
        equity = equity + r.net_pnl
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
            max_dd_frac = (dd.amount / peak.amount) if peak.amount > 0 else None
    return PerformanceFigures(
        currency=ccy,
        sample_size=n,
        wins=len(win_list),
        losses=len(loss_list),
        win_rate=(Decimal(len(win_list)) / Decimal(n)) if n else None,
        net_expectancy=(net / n) if n else None,
        average_win=(gross_win / len(win_list)) if win_list else None,
        average_loss=(gross_loss / len(loss_list)) if loss_list else None,
        profit_factor=(gross_win.amount / -gross_loss.amount) if loss_list else None,
        max_drawdown=max_dd,
        max_drawdown_fraction=max_dd_frac if max_dd.amount > 0 else (Decimal(0) if n else None),
        net_pnl=net,
    )
