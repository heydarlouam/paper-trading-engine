"""Implied volatility: inverting the pricing model.

Every other quantity in Black-Scholes is observable. Volatility is not, so in practice
the formula is run backwards: given a market price, find the volatility that reproduces
it. There is no closed form, so it is solved numerically.

Why Newton-Raphson alone is not enough
---------------------------------------
Newton's method converges quadratically and is the obvious choice: the derivative of
price with respect to volatility is vega, which is already implemented. It also fails,
and it fails in exactly the situations that matter.

**Vega goes to zero for deep in- and out-of-the-money options**, and for options close to
expiry. The Newton step is ``price_error / vega``, so as vega shrinks the step explodes:
the iterate leaps to an absurd volatility, the next vega is smaller still, and the method
either diverges or lands on a nonsensical answer. A naive implementation does not raise --
it returns 800% vol for a penny option and lets it into a risk report.

So the solver is a **hybrid**: Newton where it is well-behaved, bisection whenever a
Newton step would leave the bracket or vega is too small to trust. Bisection cannot
diverge -- it halves an interval known to contain the root -- so the worst case is slow
rather than wrong. That is the correct trade for a number that feeds a risk system.

Before iterating at all, the price is checked against its **no-arbitrage bounds**. A
quote below intrinsic value or above the underlying has no implied volatility at any
positive number, and reporting that plainly is far more useful than iterating a hundred
times to return something meaningless.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from tengine.options.blackscholes import PricingInputs, black_scholes_price, greeks
from tengine.options.contracts import OptionRight

__all__ = ["ImpliedVolatility", "NoImpliedVolatility", "implied_volatility"]

MAX_VOLATILITY: Final = 5.0
"""500%. Above this the answer is noise; meme stocks peak around 300%."""

MIN_VOLATILITY: Final = 1e-6
_PRICE_TOLERANCE: Final = 1e-8
_MIN_TRUSTED_VEGA: Final = 1e-8
"""Below this a Newton step is unreliable and bisection takes over."""


class NoImpliedVolatility(ValueError):
    """The price admits no implied volatility.

    Raised rather than returning a sentinel: a quote outside the no-arbitrage bounds is
    bad data, and a caller that silently treats it as zero vol would put a fabricated
    number into a risk report.
    """


@dataclass(frozen=True, slots=True)
class ImpliedVolatility:
    """The solved volatility, and how it was reached.

    ``iterations`` and ``used_bisection`` are returned because they are the diagnostic
    that distinguishes a clean solve from one that crawled to an answer near the edge of
    what the model can express.
    """

    volatility: float
    iterations: int
    used_bisection: bool
    price_error: float

    @property
    def converged(self) -> bool:
        return abs(self.price_error) <= 1e-6


def _bounds(inputs: PricingInputs, right: OptionRight) -> tuple[float, float]:
    """No-arbitrage bounds on a European option's price.

    A call is worth at least the discounted forward less the discounted strike, and never
    more than the discounted forward itself. Outside that, no volatility reproduces the
    price.
    """
    discount = math.exp(-inputs.rate * inputs.time_to_expiry)
    forward = inputs.spot * math.exp(-inputs.dividend_yield * inputs.time_to_expiry)
    strike = inputs.strike * discount

    if right is OptionRight.CALL:
        return max(forward - strike, 0.0), forward
    return max(strike - forward, 0.0), strike


def implied_volatility(
    market_price: float,
    inputs: PricingInputs,
    right: OptionRight,
    *,
    max_iterations: int = 100,
    initial_guess: float = 0.25,
) -> ImpliedVolatility:
    """Solve for the volatility reproducing ``market_price``."""
    if market_price < 0.0:
        raise NoImpliedVolatility(f"a negative option price ({market_price}) is not a price")
    if inputs.time_to_expiry <= 0.0:
        raise NoImpliedVolatility(
            "an expired option has no implied volatility: its price is its intrinsic "
            "value at any vol"
        )

    lower_bound, upper_bound = _bounds(inputs, right)
    if market_price < lower_bound - _PRICE_TOLERANCE:
        raise NoImpliedVolatility(
            f"price {market_price:.6f} is below the no-arbitrage floor {lower_bound:.6f}; "
            "no positive volatility reproduces it"
        )
    if market_price > upper_bound + _PRICE_TOLERANCE:
        raise NoImpliedVolatility(
            f"price {market_price:.6f} exceeds the no-arbitrage ceiling "
            f"{upper_bound:.6f}; no volatility reproduces it"
        )

    # A price sitting *on* the floor is the trap this solver exists to avoid.
    #
    # For an out-of-the-money option the floor is zero, and every sufficiently small
    # volatility reproduces a price of zero to within any tolerance. There is no root to
    # find -- the function is flat. Newton would divide by a vanishing vega, and even the
    # bracketed version would return whatever it happened to start from and report
    # convergence, because the price error genuinely is zero.
    #
    # Returning the initial guess dressed up as an answer is the worst outcome: a
    # fabricated 25% volatility entering a risk report, indistinguishable from a measured
    # one. So it is refused. An option with intrinsic value pinned at its floor is a
    # different case -- there the answer is determinate and it is exactly zero.
    if market_price <= lower_bound + _PRICE_TOLERANCE:
        if lower_bound <= _PRICE_TOLERANCE:
            raise NoImpliedVolatility(
                f"price {market_price:.6g} is at the no-arbitrage floor for an option "
                "with no intrinsic value: every small volatility reproduces it, so the "
                "implied volatility is indeterminate rather than low"
            )
        return ImpliedVolatility(
            volatility=MIN_VOLATILITY, iterations=0, used_bisection=False, price_error=0.0
        )

    def price_at(volatility: float) -> float:
        return black_scholes_price(
            PricingInputs(
                spot=inputs.spot,
                strike=inputs.strike,
                time_to_expiry=inputs.time_to_expiry,
                volatility=volatility,
                rate=inputs.rate,
                dividend_yield=inputs.dividend_yield,
            ),
            right,
        )

    # Bracket the root. Price is monotonically increasing in volatility, so the bracket
    # is valid as long as the target sits between the two endpoint prices.
    low, high = MIN_VOLATILITY, MAX_VOLATILITY
    if market_price > price_at(high):
        raise NoImpliedVolatility(
            f"price {market_price:.6f} implies volatility above {MAX_VOLATILITY:.0%}, "
            "which is past the point where the number means anything"
        )

    volatility = min(max(initial_guess, low), high)
    used_bisection = False

    for iteration in range(1, max_iterations + 1):
        computed = price_at(volatility)
        error = computed - market_price

        if abs(error) <= _PRICE_TOLERANCE:
            return ImpliedVolatility(volatility, iteration, used_bisection, error)

        # Keep the bracket tight as we go, so a fallback to bisection always has a valid
        # interval to halve -- the fallback is worthless if it has to start over.
        if error < 0.0:
            low = volatility
        else:
            high = volatility

        vega_per_unit = (
            greeks(
                PricingInputs(
                    spot=inputs.spot,
                    strike=inputs.strike,
                    time_to_expiry=inputs.time_to_expiry,
                    volatility=volatility,
                    rate=inputs.rate,
                    dividend_yield=inputs.dividend_yield,
                ),
                right,
            ).vega
            / 0.01  # greeks() reports vega per percentage point; Newton needs per unit
        )

        if abs(vega_per_unit) < _MIN_TRUSTED_VEGA:
            # Vega has collapsed -- deep ITM/OTM, or nearly expired. A Newton step here
            # divides by almost nothing and throws the iterate somewhere absurd.
            volatility = 0.5 * (low + high)
            used_bisection = True
            continue

        step = volatility - error / vega_per_unit
        if not (low < step < high) or not math.isfinite(step):
            # The step left the bracket, which means Newton is overshooting. Bisection
            # cannot: the worst case is slow, not wrong.
            volatility = 0.5 * (low + high)
            used_bisection = True
        else:
            volatility = step

    return ImpliedVolatility(
        volatility, max_iterations, used_bisection, price_at(volatility) - market_price
    )
