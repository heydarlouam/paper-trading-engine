"""Performance statistics over an equity curve.

**This is the one module in the money path that uses floating point, and the exemption
is deliberate rather than a concession.** Money must be exact because it is a count of
indivisible units and errors accumulate; a Sharpe ratio is a dimensionless statistic
whose inputs are already estimates and whose fifteenth decimal place is noise. Computing
a standard deviation in fixed point would need a square root in fixed point, which is
both harder and *less* accurate than the float it replaced.

The boundary is enforced rather than trusted: money comes **in** as exact ``Money``,
floats are used only for ratios, and no float is ever converted back into ``Money``. The
one monetary output -- peak-to-trough drawdown in currency -- is computed by subtracting
two exact equity values, never by multiplying a fraction. The architecture test asserts
that separation.

Conventions
-----------
* 252 trading days a year, the US equity convention.
* Sharpe and Sortino are annualised: the periodic figure times the square root of the
  period count, which is the standard scaling.
* Sortino uses **downside** deviation -- only periods that lost money. Penalising upside
  volatility, which Sharpe does, is the criticism Sortino exists to answer.
* Calmar is annualised return over maximum drawdown, so it asks what the return cost in
  worst-case pain rather than in variance.

Small samples
-------------
Every ratio here is meaningless on a handful of observations, and a Sharpe computed from
five days will happily print a confident-looking number. ``periods`` is returned
alongside so a caller can refuse to display one, and ``is_significant`` draws the line
at 30 -- arbitrary, but stated, which is better than an implicit zero.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from tengine.core.fixed import Money

__all__ = ["EquityPoint", "PerformanceMetrics", "compute_metrics", "returns_of"]

TRADING_DAYS: Final = 252
_MIN_SIGNIFICANT: Final = 30


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """Account equity at an instant. Exact, because it is money."""

    ts_ns: int
    equity: Money


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    """The summary. Ratios are floats; the one currency figure stays exact."""

    periods: int
    total_return: float
    annualized_return: float
    volatility: float
    sharpe: float
    sortino: float
    calmar: float
    max_drawdown: float
    """Deepest peak-to-trough decline as a fraction, always >= 0."""

    max_drawdown_amount: Money
    """The same decline in currency, computed by subtraction so it stays exact."""

    win_rate: float
    best_period: float
    worst_period: float
    starting_equity: Money
    ending_equity: Money

    @property
    def is_significant(self) -> bool:
        """Whether there are enough observations for the ratios to mean anything."""
        return self.periods >= _MIN_SIGNIFICANT

    @classmethod
    def empty(cls, equity: Money | None = None) -> PerformanceMetrics:
        """An account with no history. Zeroes, not None, so callers need no branch."""
        value = equity or Money.zero()
        return cls(
            periods=0,
            total_return=0.0,
            annualized_return=0.0,
            volatility=0.0,
            sharpe=0.0,
            sortino=0.0,
            calmar=0.0,
            max_drawdown=0.0,
            max_drawdown_amount=Money.zero(),
            win_rate=0.0,
            best_period=0.0,
            worst_period=0.0,
            starting_equity=value,
            ending_equity=value,
        )


def returns_of(curve: Sequence[EquityPoint]) -> list[float]:
    """Period-over-period simple returns.

    A period starting from zero or negative equity is skipped rather than producing an
    infinity: a return is undefined when there was nothing to return *on*, and a single
    ``inf`` would poison every statistic downstream.
    """
    out: list[float] = []
    for previous, current in itertools.pairwise(curve):
        if previous.equity.raw <= 0:
            continue
        out.append((current.equity.raw - previous.equity.raw) / previous.equity.raw)
    return out


def _stdev(values: Sequence[float], mean: float) -> float:
    """Sample standard deviation. Zero for fewer than two points."""
    if len(values) < 2:
        return 0.0
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(variance)


def _max_drawdown(curve: Sequence[EquityPoint]) -> tuple[float, Money]:
    """Deepest peak-to-trough decline, as a fraction and in currency.

    The currency figure is ``peak - trough`` on exact values, never the fraction
    multiplied back out -- that would reintroduce the rounding this design avoids.
    """
    peak = curve[0].equity
    worst_fraction = 0.0
    worst_amount = Money.zero()

    for point in curve:
        if point.equity > peak:
            peak = point.equity
        decline = peak - point.equity
        if decline > worst_amount:
            worst_amount = decline
        if peak.raw > 0:
            fraction = decline.raw / peak.raw
            worst_fraction = max(worst_fraction, fraction)

    return worst_fraction, worst_amount


def compute_metrics(
    curve: Sequence[EquityPoint],
    *,
    risk_free_rate: float = 0.0,
    periods_per_year: int = TRADING_DAYS,
) -> PerformanceMetrics:
    """Summarise an equity curve.

    ``risk_free_rate`` is an annual rate; zero is the honest default for a paper account
    that earns no interest on idle cash.
    """
    if len(curve) < 2:
        return PerformanceMetrics.empty(curve[0].equity if curve else None)

    start = curve[0].equity
    end = curve[-1].equity
    periodic = returns_of(curve)

    if not periodic or start.raw <= 0:
        return PerformanceMetrics.empty(end)

    total_return = (end.raw - start.raw) / start.raw
    mean = sum(periodic) / len(periodic)

    # Geometric annualisation from the mean periodic return. Compounding the actual
    # total return over a partial year would extrapolate wildly from a short sample.
    annualized_return = (1.0 + mean) ** periods_per_year - 1.0

    deviation = _stdev(periodic, mean)
    volatility = deviation * math.sqrt(periods_per_year)

    downside = [value for value in periodic if value < 0.0]
    downside_deviation = _stdev(downside, 0.0) * math.sqrt(periods_per_year) if downside else 0.0

    drawdown_fraction, drawdown_amount = _max_drawdown(curve)
    excess = annualized_return - risk_free_rate

    return PerformanceMetrics(
        periods=len(periodic),
        total_return=total_return,
        annualized_return=annualized_return,
        volatility=volatility,
        # A zero denominator means no variation at all. Reporting 0.0 rather than an
        # infinity keeps the number sortable, which matters for the leaderboard.
        sharpe=excess / volatility if volatility > 0.0 else 0.0,
        sortino=excess / downside_deviation if downside_deviation > 0.0 else 0.0,
        calmar=annualized_return / drawdown_fraction if drawdown_fraction > 0.0 else 0.0,
        max_drawdown=drawdown_fraction,
        max_drawdown_amount=drawdown_amount,
        win_rate=sum(1 for value in periodic if value > 0.0) / len(periodic),
        best_period=max(periodic),
        worst_period=min(periodic),
        starting_equity=start,
        ending_equity=end,
    )
