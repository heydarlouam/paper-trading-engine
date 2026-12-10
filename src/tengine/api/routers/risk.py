"""Risk, performance, and the leaderboard.

Everything here reads in-memory state -- the books, the risk gate, the equity recorder --
rather than the database. That is not an optimisation. Margin health has to reflect the
market *now*, and a figure assembled from tables written on the last fill would be stale
by exactly the interval that matters when an account is falling.

The leaderboard and tenancy
---------------------------
A leaderboard is inherently cross-tenant; that is what it is for. It therefore does not
go through the scoped repositories at all, reading the in-memory books instead, which
have no tenant predicate to bypass. What it does refuse to be is an account enumerator:
other people appear under a stable pseudonym derived from their account id, never the id
itself, and only aggregate performance is shown.

Everyone is ranked on the same numbers under the same risk policy. The documented failure
mode of a gamified simulator is that the top of the table is whoever took the most absurd
position, because nothing stopped them. The pre-trade gate applies identically to every
account, so the ranking reflects trading rather than leverage nobody was checking.
"""

from __future__ import annotations

import hashlib
from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Query, status

from tengine.api.deps import get_books, get_engine, get_equity, get_gate, get_tenant
from tengine.api.schemas import AccountRiskOut, LeaderboardEntryOut, MetricsOut
from tengine.core.clock import LiveClock
from tengine.core.events import AccountId
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.portfolio.metrics import PerformanceMetrics, compute_metrics
from tengine.risk.buying_power import (
    cash_buying_power,
    day_trade_buying_power,
    overnight_buying_power,
)
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.marks import marks_for
from tengine.runtime.risk_gate import RiskGate
from tengine.tenancy.context import TenantContext

router = APIRouter(tags=["risk"])

_clock = LiveClock()
"""Wall time is legitimate here: this is the API layer, not the engine core. The
day-trade window needs to know what "today" is, and no replay depends on it."""

_PSEUDONYM_LENGTH: Final = 8


def _pseudonym(account_id: AccountId) -> str:
    """A stable, non-reversible label for someone else's account.

    Hashed rather than sequential, so a position on the board reveals nothing about when
    an account was created or how many exist.
    """
    digest = hashlib.sha256(str(account_id).encode()).hexdigest()
    return f"trader-{digest[:_PSEUDONYM_LENGTH]}"


def _metrics_out(account_id: str, metrics: PerformanceMetrics) -> MetricsOut:
    return MetricsOut(
        account_id=account_id,
        periods=metrics.periods,
        is_significant=metrics.is_significant,
        total_return=metrics.total_return,
        annualized_return=metrics.annualized_return,
        volatility=metrics.volatility,
        sharpe=metrics.sharpe,
        sortino=metrics.sortino,
        calmar=metrics.calmar,
        max_drawdown=metrics.max_drawdown,
        max_drawdown_amount=str(metrics.max_drawdown_amount),
        win_rate=metrics.win_rate,
        best_period=metrics.best_period,
        worst_period=metrics.worst_period,
        starting_equity=str(metrics.starting_equity),
        ending_equity=str(metrics.ending_equity),
    )


@router.get("/accounts/{account_id}/risk", response_model=AccountRiskOut)
async def account_risk(
    account_id: str,
    tenant: TenantContext = Depends(get_tenant),
    gate: RiskGate = Depends(get_gate),
    engine: EngineState = Depends(get_engine),
) -> AccountRiskOut:
    """Margin health and buying power, valued at the current marks."""
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    now = _clock.now_ns()
    snapshot = gate.snapshot(account, now)
    assessment = gate.assess(account, now)

    return AccountRiskOut(
        account_id=account_id,
        mode="MARGIN" if snapshot.is_margin_account else "CASH",
        state=assessment.state.value,
        equity=str(assessment.equity),
        maintenance_requirement=str(assessment.requirement.total),
        excess=str(assessment.excess),
        deficiency=str(assessment.deficiency),
        margin_ratio_bps=assessment.margin_ratio_bps,
        cash_buying_power=str(cash_buying_power(snapshot)),
        pending_margin=str(snapshot.pending_margin),
        pending_cash=str(snapshot.pending_cash),
        overnight_buying_power=str(overnight_buying_power(snapshot, gate.policy)),
        day_trade_buying_power=str(day_trade_buying_power(snapshot, gate.policy)),
        day_trades_used=snapshot.day_trades_used,
        regime=gate.policy.regime.value,
        stale_marks=assessment.stale_marks,
    )


@router.get("/accounts/{account_id}/metrics", response_model=MetricsOut)
async def account_metrics(
    account_id: str,
    tenant: TenantContext = Depends(get_tenant),
    equity: EquityRecorder = Depends(get_equity),
) -> MetricsOut:
    """Sharpe, Sortino, Calmar, drawdown, and win rate over the sampled equity curve.

    An account with too little history gets zeroes and ``is_significant: false`` rather
    than an error: a client should be able to render the panel from the first second,
    and a Sharpe over four samples is not something to display confidently.
    """
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    return _metrics_out(account_id, compute_metrics(equity.curve(account)))


@router.get("/leaderboard", response_model=list[LeaderboardEntryOut])
async def leaderboard(
    limit: int = Query(default=20, ge=1, le=100),
    tenant: TenantContext = Depends(get_tenant),
    books: Bookkeeper = Depends(get_books),
    engine: EngineState = Depends(get_engine),
    equity: EquityRecorder = Depends(get_equity),
) -> list[LeaderboardEntryOut]:
    """Accounts ranked by total return.

    Ranked on return rather than on equity, so an account that was simply funded more
    generously does not top the board. Ties break on account id, which is arbitrary but
    stable -- a leaderboard that reshuffles between refreshes reads as broken.
    """
    rows: list[tuple[float, AccountId, PerformanceMetrics, str]] = []
    for account in books.account_ids():
        metrics = compute_metrics(equity.curve(account))
        current = books.equity(account, marks_for(engine, books, account))
        rows.append((metrics.total_return, account, metrics, str(current)))

    rows.sort(key=lambda row: (-row[0], str(row[1])))

    return [
        LeaderboardEntryOut(
            rank=position,
            display_name="you" if tenant.owns(account) else _pseudonym(account),
            is_you=tenant.owns(account),
            equity=current,
            total_return=metrics.total_return,
            sharpe=metrics.sharpe,
            max_drawdown=metrics.max_drawdown,
            periods=metrics.periods,
        )
        for position, (_, account, metrics, current) in enumerate(rows[:limit], start=1)
    ]
