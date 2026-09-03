"""Cox-Ross-Rubinstein binomial pricing, for American exercise.

Black-Scholes prices a European option exactly. US equity and ETF options are American,
and this is the model that handles the difference: at every node it takes the greater of
holding and exercising, which is precisely the choice Black-Scholes cannot express.

Where the difference actually shows up
---------------------------------------
Not everywhere, and the exceptions are the interesting part:

* An American **call on non-dividend-paying stock is never worth exercising early** --
  the classic result -- so its value equals the European one. Exercising throws away
  remaining time value and pays the strike sooner than necessary.
* An American **put** can be worth exercising early: deep in the money, the strike
  received now can be worth more than the remaining optionality, especially at high
  rates.
* A **call on a dividend-paying stock** can be worth exercising just before the
  ex-dividend date, to capture the dividend.

So a system that prices everything with Black-Scholes is right about most calls and can
be materially wrong about puts. The convergence test asserts the first case; the early
exercise test asserts the second.

CRR parameters
--------------
``u = exp(vol * sqrt(dt))``, ``d = 1/u``, ``p = (exp((r-q)*dt) - d) / (u - d)``. The lattice is
recombining -- an up-then-down move lands where down-then-up does -- which is what makes
it O(n^2) rather than O(2^n) and therefore usable at a thousand steps.

Only the value vector is held, not the whole tree: prices are rolled backwards one time
slice at a time, so memory is O(n) even though the work is O(n^2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from tengine.options.blackscholes import Greeks, PricingInputs, black_scholes_price
from tengine.options.blackscholes import greeks as bs_greeks
from tengine.options.contracts import ExerciseStyle, OptionRight

__all__ = ["DEFAULT_STEPS", "binomial_greeks", "binomial_price"]

DEFAULT_STEPS: Final = 201
"""Odd on purpose.

With an even number of steps and a strike at the money, no terminal node lands exactly
at the strike, and the price oscillates as steps increase rather than converging
smoothly. An odd count puts a node on the strike and damps that oscillation -- a
well-known wrinkle that makes a convergence plot look broken if you have not met it.
"""


@dataclass(frozen=True, slots=True)
class _Lattice:
    """A completed backward induction, plus the slice needed to read Greeks off it."""

    price: float
    dt: float
    spots: tuple[float, float, float]
    """Underlying prices at time step 2: ``S*d^2``, ``S`` (recombined), ``S*u^2``."""

    values: tuple[float, float, float]
    """Option values at those nodes."""


def _roll_back(
    inputs: PricingInputs, right: OptionRight, style: ExerciseStyle, steps: int
) -> _Lattice:
    """Price by backward induction, keeping the step-2 slice on the way past it."""
    dt = inputs.time_to_expiry / steps
    up = math.exp(inputs.volatility * math.sqrt(dt))
    down = 1.0 / up
    discount = math.exp(-inputs.rate * dt)
    growth = math.exp((inputs.rate - inputs.dividend_yield) * dt)

    probability = (growth - down) / (up - down)
    if not 0.0 <= probability <= 1.0:
        # Arbitrage in the lattice: the risk-neutral probability has left [0, 1], which
        # happens when the step is too coarse for the rate and volatility. Refusing is
        # better than returning a number that looks plausible and is meaningless.
        raise ValueError(
            f"CRR probability {probability:.4f} is outside [0, 1]: the lattice admits "
            f"arbitrage at {steps} steps for vol {inputs.volatility} and rate "
            f"{inputs.rate}. Increase the step count."
        )

    # Terminal payoffs. Node j has had j up-moves and (steps - j) down-moves.
    sign = 1.0 if right is OptionRight.CALL else -1.0
    values = [
        max(sign * (inputs.spot * up**j * down ** (steps - j) - inputs.strike), 0.0)
        for j in range(steps + 1)
    ]

    american = style is ExerciseStyle.AMERICAN
    slice_spots = (inputs.spot, inputs.spot, inputs.spot)
    slice_values = (values[0], values[0], values[0])

    for step in range(steps - 1, -1, -1):
        for j in range(step + 1):
            held = discount * (probability * values[j + 1] + (1.0 - probability) * values[j])
            if american:
                spot_here = inputs.spot * up**j * down ** (step - j)
                exercised = max(sign * (spot_here - inputs.strike), 0.0)
                # The one line Black-Scholes cannot express.
                held = max(held, exercised)
            values[j] = held

        if step == 2:
            slice_spots = (
                inputs.spot * down * down,
                inputs.spot,  # u*d == 1: the lattice recombines exactly here
                inputs.spot * up * up,
            )
            slice_values = (values[0], values[1], values[2])

    return _Lattice(price=values[0], dt=dt, spots=slice_spots, values=slice_values)


def binomial_price(
    inputs: PricingInputs,
    right: OptionRight,
    *,
    style: ExerciseStyle = ExerciseStyle.AMERICAN,
    steps: int = DEFAULT_STEPS,
) -> float:
    """Price by backward induction over a CRR lattice."""
    if steps < 1:
        raise ValueError(f"need at least one step, got {steps}")

    if inputs.is_degenerate:
        # No time or no volatility: the lattice has nothing to branch on, and the
        # closed form already answers this case correctly.
        return black_scholes_price(inputs, right)

    return _roll_back(inputs, right, style, steps).price


def early_exercise_premium(
    inputs: PricingInputs, right: OptionRight, *, steps: int = DEFAULT_STEPS
) -> float:
    """How much the right to exercise early is worth.

    Zero (to numerical noise) for a call on non-dividend-paying stock, which is the
    result worth being able to demonstrate.
    """
    american = binomial_price(inputs, right, style=ExerciseStyle.AMERICAN, steps=steps)
    european = binomial_price(inputs, right, style=ExerciseStyle.EUROPEAN, steps=steps)
    return american - european


def binomial_greeks(
    inputs: PricingInputs,
    right: OptionRight,
    *,
    style: ExerciseStyle = ExerciseStyle.AMERICAN,
    steps: int = DEFAULT_STEPS,
) -> Greeks:
    """Greeks for an option with no closed form for them.

    **Delta and gamma are read off the lattice**, not bumped, and the reason is a trap
    worth knowing about. Between node crossings a CRR price is *exactly linear* in the
    spot: scaling the initial price scales every node, and the value is then just
    ``sum of w_j * (S*x_j - K)`` over whichever terminal nodes are in the money. Curvature
    exists only where a node crosses the strike. So a bump smaller than the node spacing
    -- 0.1 against a spacing of 1.1 at 501 steps -- produces a second difference of
    exactly zero, and gamma comes back as 1e-13 instead of 0.015. It is a silent wrong
    answer, not an error, and it survives every convergence test.

    Bumping harder only trades that for a different error: a bump wide enough to straddle
    several nodes measures average curvature across the range rather than at the money.

    The tree already holds the answer. Its step-2 slice recombines exactly (``u*d == 1``),
    giving three nodes around the current spot whose values are a natural second
    difference -- no repricing, no bump size to choose, and no cancellation.

    Vega and rho are still bumped, because there is no node shortcut for them and no
    cancellation problem either: changing volatility or the rate moves every node
    smoothly. Theta comes from the same step-2 slice, where the middle node is the
    current spot two time steps later, which *is* the passage of time with nothing else
    changed.
    """
    vol_bump = 1e-4
    rate_bump = 1e-4
    if inputs.is_degenerate or steps < 2:
        # Nothing to differentiate: no lattice, or too few steps to hold a slice.
        return bs_greeks(inputs, right)

    def priced(**overrides: float) -> float:
        return binomial_price(
            PricingInputs(
                spot=inputs.spot,
                strike=inputs.strike,
                time_to_expiry=inputs.time_to_expiry,
                volatility=overrides.get("volatility", inputs.volatility),
                rate=overrides.get("rate", inputs.rate),
                dividend_yield=inputs.dividend_yield,
            ),
            right,
            style=style,
            steps=steps,
        )

    lattice = _roll_back(inputs, right, style, steps)
    base = lattice.price
    (down_spot, mid_spot, up_spot) = lattice.spots
    (down_value, mid_value, up_value) = lattice.values

    # The two one-sided slopes either side of the current spot...
    upper_slope = (up_value - mid_value) / (up_spot - mid_spot)
    lower_slope = (mid_value - down_value) / (mid_spot - down_spot)

    # ...average to delta, and their difference over the interval is gamma.
    delta = (up_value - down_value) / (up_spot - down_spot)
    gamma = (upper_slope - lower_slope) / (0.5 * (up_spot - down_spot))

    vega = (priced(volatility=inputs.volatility + vol_bump) - base) / vol_bump * 0.01
    rho = (priced(rate=inputs.rate + rate_bump) - base) / rate_bump * 0.01

    # The middle step-2 node sits at the current spot, two time steps on. The difference
    # from today is therefore the passage of 2*dt with the underlying unchanged, which
    # is exactly what theta measures -- and it needs no second lattice.
    theta_per_year = (mid_value - base) / (2.0 * lattice.dt)

    return Greeks(
        price=base,
        delta=delta,
        gamma=gamma,
        vega=vega,
        # Quoted per calendar day, matching the analytic Greeks and every broker screen.
        theta=theta_per_year / 365.0,
        rho=rho,
    )
