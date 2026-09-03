"""Pricing, Greeks, and implied volatility.

The tests that matter here are the ones that can fail for a reason outside the code's
own logic. Anything self-referential -- price it, then assert it equals what it priced --
is worthless, so the assertions are anchored to three things the implementation cannot
influence:

* **published values**, from Hull's worked example;
* **put-call parity**, a no-arbitrage identity that holds for any correct European
  model and therefore catches a sign error or a misplaced discount immediately;
* **known theoretical results**, above all that an American call on non-dividend-paying
  stock has *exactly* zero early-exercise premium.

Tolerances are stated as what they are. Parity should hold to machine epsilon because it
is an algebraic identity; a lattice converging to a closed form should not, and asserting
1e-15 there would be asserting something false.
"""

from __future__ import annotations

import math

import pytest

from tengine.options.binomial import binomial_greeks, binomial_price, early_exercise_premium
from tengine.options.blackscholes import (
    PricingInputs,
    black_scholes_price,
    greeks,
    norm_cdf,
    put_call_parity_gap,
)
from tengine.options.contracts import ExerciseStyle, OptionRight
from tengine.options.iv import (
    MAX_VOLATILITY,
    NoImpliedVolatility,
    implied_volatility,
)

# Hull, *Options, Futures and Other Derivatives*, the stock-option worked example:
# S=42, K=40, r=10%, vol=20%, T=0.5. The book gives c=4.76 and p=0.81.
HULL = PricingInputs(spot=42.0, strike=40.0, time_to_expiry=0.5, volatility=0.20, rate=0.10)

ATM = PricingInputs(spot=100.0, strike=100.0, time_to_expiry=1.0, volatility=0.25, rate=0.05)


class TestTheNormalDistribution:
    """``erf``-based, so it should be right to the last digit, not approximately right."""

    def test_it_is_symmetric_about_zero(self) -> None:
        assert norm_cdf(0.0) == pytest.approx(0.5, abs=1e-15)

    @pytest.mark.parametrize("x", [0.25, 1.0, 1.96, 3.0])
    def test_the_tails_mirror(self, x: float) -> None:
        assert norm_cdf(x) + norm_cdf(-x) == pytest.approx(1.0, abs=1e-15)

    def test_it_matches_the_textbook_critical_value(self) -> None:
        """1.96 is the two-sided 95% point every statistics table lists."""
        assert norm_cdf(1.96) == pytest.approx(0.975, abs=1e-5)


class TestPublishedValues:
    def test_hull_call(self) -> None:
        assert black_scholes_price(HULL, OptionRight.CALL) == pytest.approx(4.76, abs=0.005)

    def test_hull_put(self) -> None:
        assert black_scholes_price(HULL, OptionRight.PUT) == pytest.approx(0.81, abs=0.005)


class TestPutCallParity:
    """An identity, so it holds to machine epsilon or the implementation is wrong."""

    @pytest.mark.parametrize("spot", [50.0, 90.0, 100.0, 110.0, 200.0])
    @pytest.mark.parametrize("time", [0.02, 0.25, 1.0, 3.0])
    @pytest.mark.parametrize("volatility", [0.05, 0.20, 0.75])
    @pytest.mark.parametrize(("rate", "dividend"), [(0.0, 0.0), (0.05, 0.0), (0.04, 0.03)])
    def test_parity_holds_across_the_grid(
        self, spot: float, time: float, volatility: float, rate: float, dividend: float
    ) -> None:
        inputs = PricingInputs(
            spot=spot,
            strike=100.0,
            time_to_expiry=time,
            volatility=volatility,
            rate=rate,
            dividend_yield=dividend,
        )
        # Scaled by the magnitudes involved: an absolute epsilon would be a stricter
        # test for a $50 option than a $200 one, which is not the intent.
        assert put_call_parity_gap(inputs) == pytest.approx(0.0, abs=1e-10 * max(spot, 100.0))


class TestDegenerateCases:
    """Where the closed form divides by zero. These must not produce NaN."""

    @pytest.mark.parametrize("right", list(OptionRight))
    @pytest.mark.parametrize("volatility", [0.0, 0.3])
    def test_an_expired_option_is_worth_its_intrinsic_value(
        self, right: OptionRight, volatility: float
    ) -> None:
        inputs = PricingInputs(
            spot=110.0, strike=100.0, time_to_expiry=0.0, volatility=volatility, rate=0.05
        )
        expected = 10.0 if right is OptionRight.CALL else 0.0
        assert black_scholes_price(inputs, right) == pytest.approx(expected, abs=1e-12)

    def test_zero_volatility_gives_discounted_intrinsic(self) -> None:
        inputs = PricingInputs(
            spot=110.0, strike=100.0, time_to_expiry=1.0, volatility=0.0, rate=0.05
        )
        expected = 110.0 - 100.0 * math.exp(-0.05)
        assert black_scholes_price(inputs, OptionRight.CALL) == pytest.approx(expected, abs=1e-12)

    @pytest.mark.parametrize("right", list(OptionRight))
    def test_the_greeks_stay_finite_at_expiry(self, right: OptionRight) -> None:
        """A single expiring position must not turn a portfolio total into NaN."""
        inputs = PricingInputs(
            spot=110.0, strike=100.0, time_to_expiry=0.0, volatility=0.3, rate=0.05
        )
        result = greeks(inputs, right)
        for value in (result.price, result.delta, result.gamma, result.vega, result.theta):
            assert math.isfinite(value)

    def test_an_expired_itm_call_has_delta_one(self) -> None:
        inputs = PricingInputs(
            spot=110.0, strike=100.0, time_to_expiry=0.0, volatility=0.3, rate=0.05
        )
        assert greeks(inputs, OptionRight.CALL).delta == 1.0
        assert greeks(inputs, OptionRight.PUT).delta == 0.0


class TestGreeks:
    def test_delta_is_bounded(self) -> None:
        assert 0.0 <= greeks(ATM, OptionRight.CALL).delta <= 1.0
        assert -1.0 <= greeks(ATM, OptionRight.PUT).delta <= 0.0

    def test_the_delta_relationship_between_a_call_and_a_put(self) -> None:
        """``delta_call - delta_put == e^{-qT}``, which is 1 without dividends.

        The differentiated form of put-call parity, and a sharper check on the two
        deltas than any single value.
        """
        call = greeks(ATM, OptionRight.CALL).delta
        put = greeks(ATM, OptionRight.PUT).delta
        assert call - put == pytest.approx(1.0, abs=1e-12)

    def test_gamma_and_vega_do_not_depend_on_the_right(self) -> None:
        """Both are second-order in the same density, so a call and a put share them."""
        call = greeks(ATM, OptionRight.CALL)
        put = greeks(ATM, OptionRight.PUT)
        assert call.gamma == pytest.approx(put.gamma, rel=1e-12)
        assert call.vega == pytest.approx(put.vega, rel=1e-12)

    def test_a_long_option_loses_value_as_time_passes(self) -> None:
        assert greeks(ATM, OptionRight.CALL).theta < 0.0

    @pytest.mark.parametrize("right", list(OptionRight))
    def test_analytic_greeks_agree_with_bumping_the_price(self, right: OptionRight) -> None:
        """The strongest available check: the closed forms are derivatives, so they must
        match a finite difference of the price function they claim to differentiate."""
        analytic = greeks(ATM, right)
        bump = 1e-5

        def priced(spot: float) -> float:
            return black_scholes_price(
                PricingInputs(
                    spot=spot,
                    strike=ATM.strike,
                    time_to_expiry=ATM.time_to_expiry,
                    volatility=ATM.volatility,
                    rate=ATM.rate,
                ),
                right,
            )

        numeric_delta = (priced(ATM.spot + bump) - priced(ATM.spot - bump)) / (2 * bump)
        assert analytic.delta == pytest.approx(numeric_delta, abs=1e-6)

    def test_vega_is_quoted_per_percentage_point(self) -> None:
        """The scaling convention, asserted rather than assumed.

        Vega per *unit* of volatility is a hundred times larger, and a from-scratch
        implementation that reports the wrong one disagrees with every broker screen.
        """
        analytic = greeks(ATM, OptionRight.CALL).vega
        bump = 0.01
        moved = black_scholes_price(
            PricingInputs(
                spot=ATM.spot,
                strike=ATM.strike,
                time_to_expiry=ATM.time_to_expiry,
                volatility=ATM.volatility + bump,
                rate=ATM.rate,
            ),
            OptionRight.CALL,
        )
        assert analytic == pytest.approx(moved - ATM_CALL_PRICE, abs=1e-3)

    def test_theta_is_quoted_per_calendar_day(self) -> None:
        annual = greeks(ATM, OptionRight.CALL).theta * 365.0
        # A one-year ATM call loses roughly its whole time value over the year, so the
        # annualised figure should be the same order as the price -- not 365x it.
        assert abs(annual) < ATM_CALL_PRICE * 2.0


ATM_CALL_PRICE = black_scholes_price(ATM, OptionRight.CALL)


class TestBinomialConvergence:
    def test_it_converges_to_black_scholes_for_european_inputs(self) -> None:
        """The check that the lattice is actually right, rather than merely stable."""
        exact = black_scholes_price(ATM, OptionRight.CALL)
        errors = [
            abs(
                binomial_price(ATM, OptionRight.CALL, style=ExerciseStyle.EUROPEAN, steps=steps)
                - exact
            )
            for steps in (11, 51, 201, 1001)
        ]
        assert errors == sorted(errors, reverse=True), "error must shrink with steps"
        assert errors[-1] < 5e-3

    @pytest.mark.parametrize("right", list(OptionRight))
    def test_an_odd_step_count_is_used_by_default(self, right: OptionRight) -> None:
        """Guards the anti-oscillation choice, which is easy to 'tidy' away."""
        from tengine.options.binomial import DEFAULT_STEPS

        assert DEFAULT_STEPS % 2 == 1

    def test_a_lattice_too_coarse_to_be_arbitrage_free_is_refused(self) -> None:
        """Returning a plausible-looking number here would be worse than raising."""
        inputs = PricingInputs(
            spot=100.0, strike=100.0, time_to_expiry=1.0, volatility=0.01, rate=0.5
        )
        with pytest.raises(ValueError, match="outside"):
            binomial_price(inputs, OptionRight.CALL, steps=2)


class TestEarlyExercise:
    def test_an_american_call_on_non_dividend_stock_is_never_exercised_early(self) -> None:
        """The classic result. Exercising throws away time value and pays the strike
        sooner than necessary, so the American and European values coincide exactly."""
        premium = early_exercise_premium(ATM, OptionRight.CALL, steps=201)
        assert premium == pytest.approx(0.0, abs=1e-12)

    def test_a_deep_in_the_money_american_put_is_worth_more_than_european(self) -> None:
        """The case Black-Scholes gets wrong, which is why the lattice exists."""
        inputs = PricingInputs(
            spot=60.0, strike=100.0, time_to_expiry=1.0, volatility=0.25, rate=0.10
        )
        assert early_exercise_premium(inputs, OptionRight.PUT, steps=201) > 0.5

    def test_a_dividend_makes_early_call_exercise_worth_something(self) -> None:
        """With a yield above the rate, capturing the dividend can beat holding."""
        inputs = PricingInputs(
            spot=120.0,
            strike=100.0,
            time_to_expiry=1.0,
            volatility=0.20,
            rate=0.02,
            dividend_yield=0.10,
        )
        assert early_exercise_premium(inputs, OptionRight.CALL, steps=201) > 0.0

    def test_american_is_never_worth_less_than_european(self) -> None:
        """A strictly larger set of choices cannot be worth less. Any negative premium
        means the backward induction has a bug."""
        for spot in (70.0, 100.0, 130.0):
            for right in OptionRight:
                inputs = PricingInputs(
                    spot=spot,
                    strike=100.0,
                    time_to_expiry=0.5,
                    volatility=0.3,
                    rate=0.05,
                )
                assert early_exercise_premium(inputs, right, steps=101) >= -1e-12


class TestBinomialGreeks:
    @pytest.mark.parametrize("right", list(OptionRight))
    def test_lattice_greeks_track_the_analytic_ones(self, right: OptionRight) -> None:
        """For European inputs the two models agree, so their Greeks must too."""
        analytic = greeks(ATM, right)
        lattice = binomial_greeks(ATM, right, style=ExerciseStyle.EUROPEAN, steps=501)

        assert lattice.delta == pytest.approx(analytic.delta, abs=1e-3)
        assert lattice.gamma == pytest.approx(analytic.gamma, abs=1e-3)
        assert lattice.vega == pytest.approx(analytic.vega, abs=1e-3)
        assert lattice.rho == pytest.approx(analytic.rho, abs=1e-3)
        assert lattice.theta == pytest.approx(analytic.theta, abs=1e-3)

    @pytest.mark.parametrize("steps", [51, 201, 501, 1001])
    def test_gamma_is_not_destroyed_by_the_step_count(self, steps: int) -> None:
        """Regression: gamma used to come back as ~1e-13 at high step counts.

        Between node crossings a CRR price is *exactly* linear in the spot, so a bumped
        second difference cancels to floating-point noise whenever the bump is smaller
        than the node spacing -- and the spacing shrinks as steps rise, so the bug got
        worse the more accurate the lattice became. It broke no other test: the price
        stayed right and convergence still looked perfect.
        """
        analytic = greeks(ATM, OptionRight.CALL).gamma
        lattice = binomial_greeks(
            ATM, OptionRight.CALL, style=ExerciseStyle.EUROPEAN, steps=steps
        ).gamma

        assert lattice > 1e-4, "gamma has collapsed into numerical noise"
        assert lattice == pytest.approx(analytic, rel=0.05)

    def test_an_american_put_has_greeks_where_black_scholes_would_mislead(self) -> None:
        """The case the lattice exists for: deep ITM, where early exercise binds and the
        European delta is materially wrong."""
        inputs = PricingInputs(
            spot=60.0, strike=100.0, time_to_expiry=1.0, volatility=0.25, rate=0.10
        )
        american = binomial_greeks(inputs, OptionRight.PUT, steps=301)
        european = greeks(inputs, OptionRight.PUT)

        assert american.delta < european.delta, "early exercise steepens the put's delta"
        assert -1.0 <= american.delta <= 0.0


class TestImpliedVolatility:
    @pytest.mark.parametrize("volatility", [0.05, 0.20, 0.55, 0.80, 2.50])
    @pytest.mark.parametrize("right", list(OptionRight))
    def test_it_recovers_the_volatility_it_was_priced_with(
        self, volatility: float, right: OptionRight
    ) -> None:
        inputs = PricingInputs(
            spot=100.0, strike=105.0, time_to_expiry=0.5, volatility=volatility, rate=0.03
        )
        target = black_scholes_price(inputs, right)
        solved = implied_volatility(target, inputs, right)
        assert solved.volatility == pytest.approx(volatility, abs=1e-6)
        assert solved.converged

    def test_bisection_takes_over_where_newton_would_diverge(self) -> None:
        """Far out of the money with a poor starting guess: vega is ~3e-3, so a Newton
        step from 5% overshoots badly. The whole point of the hybrid."""
        inputs = PricingInputs(
            spot=100.0, strike=250.0, time_to_expiry=0.05, volatility=1.5, rate=0.02
        )
        target = black_scholes_price(inputs, OptionRight.CALL)
        solved = implied_volatility(target, inputs, OptionRight.CALL, initial_guess=0.05)

        assert solved.used_bisection, "this case must not be solvable by Newton alone"
        assert solved.volatility == pytest.approx(1.5, abs=1e-6)

    def test_a_price_at_the_floor_with_no_intrinsic_value_is_refused(self) -> None:
        """The trap worth failing loudly on.

        Every small volatility reproduces a price of zero, so there is no root to find.
        Returning the initial guess would put a fabricated 25% into a risk report,
        indistinguishable from a measured one.
        """
        inputs = PricingInputs(
            spot=100.0, strike=200.0, time_to_expiry=0.01, volatility=0.15, rate=0.03
        )
        price = black_scholes_price(inputs, OptionRight.CALL)
        assert price == 0.0, "precondition: the price underflows to exactly zero"

        with pytest.raises(NoImpliedVolatility, match="indeterminate"):
            implied_volatility(price, inputs, OptionRight.CALL)

    def test_an_option_pinned_at_its_intrinsic_value_has_zero_volatility(self) -> None:
        """Determinate, unlike the case above, because the floor is not zero."""
        inputs = PricingInputs(
            spot=200.0, strike=100.0, time_to_expiry=0.5, volatility=0.2, rate=0.0
        )
        solved = implied_volatility(100.0, inputs, OptionRight.CALL)
        assert solved.volatility == pytest.approx(0.0, abs=1e-5)

    def test_a_price_below_intrinsic_value_is_refused(self) -> None:
        inputs = PricingInputs(
            spot=200.0, strike=100.0, time_to_expiry=0.5, volatility=0.2, rate=0.0
        )
        with pytest.raises(NoImpliedVolatility, match="floor"):
            implied_volatility(50.0, inputs, OptionRight.CALL)

    def test_a_price_above_the_underlying_is_refused(self) -> None:
        with pytest.raises(NoImpliedVolatility, match="ceiling"):
            implied_volatility(500.0, ATM, OptionRight.CALL)

    def test_a_negative_price_is_refused(self) -> None:
        with pytest.raises(NoImpliedVolatility, match="not a price"):
            implied_volatility(-1.0, ATM, OptionRight.CALL)

    def test_an_expired_option_is_refused(self) -> None:
        inputs = PricingInputs(
            spot=100.0, strike=100.0, time_to_expiry=0.0, volatility=0.2, rate=0.0
        )
        with pytest.raises(NoImpliedVolatility, match="expired"):
            implied_volatility(1.0, inputs, OptionRight.CALL)

    def test_a_price_implying_an_absurd_volatility_is_refused(self) -> None:
        """Below the ceiling but above what 500% vol can produce."""
        ceiling = black_scholes_price(
            PricingInputs(
                spot=ATM.spot,
                strike=ATM.strike,
                time_to_expiry=ATM.time_to_expiry,
                volatility=MAX_VOLATILITY,
                rate=ATM.rate,
            ),
            OptionRight.CALL,
        )
        with pytest.raises(NoImpliedVolatility, match="past the point"):
            implied_volatility(ceiling + 0.01, ATM, OptionRight.CALL)

    def test_the_solve_is_quick_when_the_guess_is_reasonable(self) -> None:
        """Newton's quadratic convergence, asserted so a regression to pure bisection
        (which would still pass every correctness test above) is visible."""
        solved = implied_volatility(ATM_CALL_PRICE, ATM, OptionRight.CALL)
        assert solved.iterations <= 6
        assert not solved.used_bisection
