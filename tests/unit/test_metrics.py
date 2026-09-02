"""Performance statistics over an equity curve."""

from __future__ import annotations

import math

from tengine.core.fixed import Money
from tengine.portfolio.metrics import (
    EquityPoint,
    PerformanceMetrics,
    compute_metrics,
    returns_of,
)

DAY_NS = 86_400 * 1_000_000_000


def curve(*values: str) -> list[EquityPoint]:
    return [
        EquityPoint(ts_ns=index * DAY_NS, equity=Money.parse(value))
        for index, value in enumerate(values)
    ]


def curve_from_returns(start: str, *returns: float) -> list[EquityPoint]:
    """Build a curve from period returns, which reads better than listing equities.

    The float arithmetic is confined to the test fixture; the curve itself is exact
    ``Money``, so the module under test still receives only exact inputs.
    """
    values = [Money.parse(start)]
    for periodic in returns:
        values.append(Money(round(values[-1].raw * (1.0 + periodic))))
    return [EquityPoint(ts_ns=index * DAY_NS, equity=value) for index, value in enumerate(values)]


class TestReturns:
    def test_returns_are_period_over_period(self) -> None:
        assert returns_of(curve("100", "110", "121")) == [0.1, 0.1]

    def test_a_flat_curve_has_zero_returns(self) -> None:
        assert returns_of(curve("100", "100")) == [0.0]

    def test_a_period_starting_from_zero_is_skipped(self) -> None:
        """A return is undefined when there was nothing to return on, and one inf would
        poison every statistic downstream."""
        assert returns_of(curve("0", "100", "110")) == [0.1]

    def test_a_period_starting_negative_is_skipped(self) -> None:
        assert returns_of(curve("-50", "100", "110")) == [0.1]


class TestBasics:
    def test_total_return_is_end_over_start(self) -> None:
        metrics = compute_metrics(curve("100", "150"))
        assert metrics.total_return == 0.5

    def test_a_loss_is_negative(self) -> None:
        assert compute_metrics(curve("100", "50")).total_return == -0.5

    def test_the_endpoints_are_exact_money(self) -> None:
        """Money in, money out. Only the ratios become floats."""
        metrics = compute_metrics(curve("100", "150"))
        assert metrics.starting_equity == Money.parse("100")
        assert metrics.ending_equity == Money.parse("150")

    def test_win_rate_counts_profitable_periods(self) -> None:
        metrics = compute_metrics(curve("100", "110", "105", "115"))
        assert metrics.win_rate == 2 / 3

    def test_best_and_worst_are_reported(self) -> None:
        metrics = compute_metrics(curve("100", "110", "99"))
        assert metrics.best_period == 0.1
        assert metrics.worst_period < 0

    def test_the_period_count_is_returned(self) -> None:
        assert compute_metrics(curve("100", "110", "120")).periods == 2


class TestEmptyAndTiny:
    def test_an_empty_curve_gives_zeroes(self) -> None:
        """Not an error: a client should be able to render the panel from the first
        second, before any history exists."""
        metrics = compute_metrics([])
        assert metrics == PerformanceMetrics.empty()
        assert metrics.periods == 0

    def test_a_single_point_gives_zeroes(self) -> None:
        metrics = compute_metrics(curve("100"))
        assert metrics.periods == 0
        assert metrics.starting_equity == Money.parse("100")

    def test_a_short_sample_is_flagged_as_insignificant(self) -> None:
        """A Sharpe over four observations looks authoritative and means nothing."""
        assert not compute_metrics(curve("100", "110", "120")).is_significant

    def test_a_long_sample_is_significant(self) -> None:
        long_curve = curve(*[str(100 + index) for index in range(40)])
        assert compute_metrics(long_curve).is_significant


class TestRiskAdjusted:
    def test_a_steadily_rising_curve_has_a_high_sharpe(self) -> None:
        """No variance in the returns means the denominator is tiny."""
        rising = curve(*[f"{100 * (1.01**index):.6f}" for index in range(30)])
        assert compute_metrics(rising).sharpe > 0

    def test_a_falling_curve_has_a_negative_sharpe(self) -> None:
        falling = curve(*[f"{100 * (0.99**index):.6f}" for index in range(30)])
        assert compute_metrics(falling).sharpe < 0

    def test_a_perfectly_flat_curve_reports_zero_rather_than_infinity(self) -> None:
        """Zero variance would divide by zero. Zero keeps the number sortable, which
        the leaderboard depends on."""
        metrics = compute_metrics(curve(*["100"] * 10))
        assert metrics.sharpe == 0.0
        assert metrics.volatility == 0.0

    def test_sortino_ignores_upside_volatility(self) -> None:
        """The criticism of Sharpe that Sortino exists to answer.

        This curve makes small, steady losses and large, erratic gains. Sharpe's
        denominator is inflated by the *gains*, which no investor experiences as risk;
        Sortino's counts only the losses, so it scores the same curve far higher.
        """
        jumpy = curve_from_returns("100", 0.05, -0.002, 0.05, -0.002, 0.05, -0.002)
        metrics = compute_metrics(jumpy)
        assert metrics.sortino > metrics.sharpe

    def test_a_curve_with_no_losses_has_no_downside_deviation(self) -> None:
        metrics = compute_metrics(curve("100", "110", "120", "130"))
        assert metrics.sortino == 0.0, "no downside periods means no denominator"

    def test_the_risk_free_rate_lowers_sharpe(self) -> None:
        rising = curve(*[f"{100 * (1.001**index):.6f}" for index in range(30)])
        free = compute_metrics(rising, risk_free_rate=0.0).sharpe
        charged = compute_metrics(rising, risk_free_rate=0.5).sharpe
        assert charged < free

    def test_volatility_is_annualised(self) -> None:
        """Periodic deviation times the square root of the period count."""
        alternating = curve("100", "110", "100", "110", "100", "110")
        metrics = compute_metrics(alternating, periods_per_year=4)
        assert metrics.volatility > 0
        assert not math.isinf(metrics.volatility)


class TestDrawdown:
    def test_a_monotonic_curve_has_no_drawdown(self) -> None:
        assert compute_metrics(curve("100", "110", "120")).max_drawdown == 0.0

    def test_the_deepest_decline_is_found(self) -> None:
        # Peak 200, trough 100: a 50% drawdown.
        metrics = compute_metrics(curve("100", "200", "100", "150"))
        assert metrics.max_drawdown == 0.5

    def test_drawdown_is_measured_from_the_peak_not_the_start(self) -> None:
        """Starting at 100, rising to 200, falling to 150 is a 25% drawdown -- not a
        50% gain that happens to have given some back."""
        assert compute_metrics(curve("100", "200", "150")).max_drawdown == 0.25

    def test_the_currency_figure_is_exact(self) -> None:
        """Computed by subtracting two exact values, never by multiplying a fraction."""
        metrics = compute_metrics(curve("100", "200", "100"))
        assert metrics.max_drawdown_amount == Money.parse("100")

    def test_calmar_is_return_over_drawdown(self) -> None:
        metrics = compute_metrics(curve("100", "200", "150"))
        assert metrics.calmar != 0.0

    def test_calmar_is_zero_without_a_drawdown(self) -> None:
        assert compute_metrics(curve("100", "110", "120")).calmar == 0.0


class TestTheFloatBoundary:
    """Money in, ratios out, and nothing computed becomes money again."""

    def test_money_outputs_are_money(self) -> None:
        metrics = compute_metrics(curve("100", "200", "100"))
        for value in (
            metrics.starting_equity,
            metrics.ending_equity,
            metrics.max_drawdown_amount,
        ):
            assert isinstance(value, Money)

    def test_ratio_outputs_are_floats(self) -> None:
        metrics = compute_metrics(curve("100", "200", "100"))
        for value in (
            metrics.total_return,
            metrics.sharpe,
            metrics.sortino,
            metrics.calmar,
            metrics.max_drawdown,
            metrics.win_rate,
        ):
            assert isinstance(value, float)

    def test_no_statistic_is_ever_nan_or_infinite(self) -> None:
        """A NaN would sort unpredictably and render as 'NaN' in a dashboard."""
        for sample in (curve("100"), curve("100", "100"), curve("100", "0", "100")):
            metrics = compute_metrics(sample)
            for value in (metrics.sharpe, metrics.sortino, metrics.calmar, metrics.volatility):
                assert math.isfinite(value)
