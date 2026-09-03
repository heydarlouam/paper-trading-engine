"""Black-Scholes pricing and analytic Greeks.

Written out rather than imported, because for this project the implementation is the
point. There is no scipy dependency either: the standard normal CDF is
``0.5 * (1 + erf(x / sqrt(2)))`` and ``math.erf`` is in the standard library, correctly
rounded to within one ulp.

What Black-Scholes is and is not
--------------------------------
It prices a **European** option exactly, under its assumptions. US equity and ETF options
are **American**, and for those this is an approximation that is very good for calls on
non-dividend-paying stock (early exercise is never optimal, so the American and European
values coincide) and can be materially wrong for puts, where exercising early to collect
the strike sooner is sometimes worth more than the remaining time value. That gap is what
``binomial.py`` exists to close, and knowing where the gap is matters more than either
model on its own.

The degenerate cases are handled explicitly
--------------------------------------------
At expiry, or with zero volatility, the formula divides by zero. Those are not errors --
they are the boundary where the option is simply worth its intrinsic value (discounted,
for the zero-vol case) -- so they are answered directly rather than allowed to produce a
NaN that propagates into a portfolio valuation and turns a dashboard into gibberish.

Greeks are per the usual market conventions, which are *not* the raw partial derivatives:

* **theta** is per calendar day, not per year, because that is how it is quoted;
* **vega** is per one percentage point of volatility, not per unit;
* **rho** is per one percentage point of rate.

Those scalings are where a from-scratch implementation most often disagrees with a
published table, so each is applied in one place and named.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from tengine.options.contracts import OptionRight

__all__ = ["Greeks", "PricingInputs", "black_scholes_price", "greeks", "norm_cdf", "norm_pdf"]

_SQRT_TWO: Final = math.sqrt(2.0)
_INV_SQRT_TWO_PI: Final = 1.0 / math.sqrt(2.0 * math.pi)
_PERCENT: Final = 0.01
"""Vega and rho are quoted per percentage point, not per unit."""


def norm_cdf(x: float) -> float:
    """Standard normal CDF via ``erf``. No scipy, no lookup table, no approximation."""
    return 0.5 * (1.0 + math.erf(x / _SQRT_TWO))


def norm_pdf(x: float) -> float:
    """Standard normal density."""
    return _INV_SQRT_TWO_PI * math.exp(-0.5 * x * x)


@dataclass(frozen=True, slots=True)
class PricingInputs:
    """Everything a model needs, in floats and years.

    A value object rather than eight positional arguments, because ``(spot, strike,
    rate, vol, time)`` is exactly the kind of signature where two arguments get
    transposed and the result is merely *wrong* rather than an error.
    """

    spot: float
    strike: float
    time_to_expiry: float
    """In years. Zero means expired."""

    volatility: float
    """Annualised, as a decimal: 0.25 is 25%."""

    rate: float = 0.0
    """Risk-free rate, continuously compounded. Zero is the honest default for a paper
    account, and it is also what makes put-call parity reduce to the simple form."""

    dividend_yield: float = 0.0
    """Continuous dividend yield. Non-zero is what makes early exercise of an American
    *call* potentially optimal, which is otherwise never the case."""

    def __post_init__(self) -> None:
        if self.spot <= 0.0:
            raise ValueError(f"spot must be positive, got {self.spot}")
        if self.strike <= 0.0:
            raise ValueError(f"strike must be positive, got {self.strike}")
        if self.time_to_expiry < 0.0:
            raise ValueError("time to expiry cannot be negative; an expired option is 0")
        if self.volatility < 0.0:
            raise ValueError(f"volatility cannot be negative, got {self.volatility}")

    @property
    def is_degenerate(self) -> bool:
        """Whether the closed form divides by zero and intrinsic value is the answer."""
        return self.time_to_expiry <= 0.0 or self.volatility <= 0.0

    def d1_d2(self) -> tuple[float, float]:
        """The two standardised distances. Undefined in the degenerate cases."""
        vol_sqrt_t = self.volatility * math.sqrt(self.time_to_expiry)
        d1 = (
            math.log(self.spot / self.strike)
            + (self.rate - self.dividend_yield + 0.5 * self.volatility**2) * self.time_to_expiry
        ) / vol_sqrt_t
        return d1, d1 - vol_sqrt_t


@dataclass(frozen=True, slots=True)
class Greeks:
    """Sensitivities, in the units they are quoted in."""

    price: float
    delta: float
    """Change in price per $1 of underlying. Bounded [0, 1] for calls, [-1, 0] for puts."""

    gamma: float
    """Change in delta per $1 of underlying. Always positive for a long option."""

    vega: float
    """Change in price per **one percentage point** of volatility."""

    theta: float
    """Change in price per **calendar day**. Negative for a long option."""

    rho: float
    """Change in price per **one percentage point** of rate."""


def _discounted_intrinsic(inputs: PricingInputs, right: OptionRight) -> float:
    """The answer when the closed form does not apply.

    With no time or no volatility there is no optionality left: the value is the payoff,
    discounted back if there is still time on the clock (the zero-volatility case).
    """
    discount = math.exp(-inputs.rate * inputs.time_to_expiry)
    carry = math.exp(-inputs.dividend_yield * inputs.time_to_expiry)
    forward = inputs.spot * carry
    if right is OptionRight.CALL:
        return max(forward - inputs.strike * discount, 0.0)
    return max(inputs.strike * discount - forward, 0.0)


def black_scholes_price(inputs: PricingInputs, right: OptionRight) -> float:
    """European option value."""
    if inputs.is_degenerate:
        return _discounted_intrinsic(inputs, right)

    d1, d2 = inputs.d1_d2()
    discount = math.exp(-inputs.rate * inputs.time_to_expiry)
    carry = math.exp(-inputs.dividend_yield * inputs.time_to_expiry)

    if right is OptionRight.CALL:
        return inputs.spot * carry * norm_cdf(d1) - inputs.strike * discount * norm_cdf(d2)
    return inputs.strike * discount * norm_cdf(-d2) - inputs.spot * carry * norm_cdf(-d1)


def greeks(inputs: PricingInputs, right: OptionRight) -> Greeks:
    """Price and all five analytic sensitivities."""
    price = black_scholes_price(inputs, right)

    if inputs.is_degenerate:
        # No optionality: delta is 0 or 1 depending on which side of the strike the spot
        # sits, and every second-order sensitivity is zero. Returning this rather than
        # NaN keeps a portfolio total finite when one position happens to be expiring.
        itm = (
            inputs.spot > inputs.strike
            if right is OptionRight.CALL
            else inputs.spot < inputs.strike
        )
        sign = 1.0 if right is OptionRight.CALL else -1.0
        return Greeks(
            price=price,
            delta=sign if itm else 0.0,
            gamma=0.0,
            vega=0.0,
            theta=0.0,
            rho=0.0,
        )

    d1, d2 = inputs.d1_d2()
    time = inputs.time_to_expiry
    sqrt_t = math.sqrt(time)
    discount = math.exp(-inputs.rate * time)
    carry = math.exp(-inputs.dividend_yield * time)
    density = norm_pdf(d1)

    gamma = carry * density / (inputs.spot * inputs.volatility * sqrt_t)
    vega = inputs.spot * carry * density * sqrt_t * _PERCENT

    if right is OptionRight.CALL:
        delta = carry * norm_cdf(d1)
        theta_per_year = (
            -inputs.spot * carry * density * inputs.volatility / (2.0 * sqrt_t)
            - inputs.rate * inputs.strike * discount * norm_cdf(d2)
            + inputs.dividend_yield * inputs.spot * carry * norm_cdf(d1)
        )
        rho = inputs.strike * time * discount * norm_cdf(d2) * _PERCENT
    else:
        delta = -carry * norm_cdf(-d1)
        theta_per_year = (
            -inputs.spot * carry * density * inputs.volatility / (2.0 * sqrt_t)
            + inputs.rate * inputs.strike * discount * norm_cdf(-d2)
            - inputs.dividend_yield * inputs.spot * carry * norm_cdf(-d1)
        )
        rho = -inputs.strike * time * discount * norm_cdf(-d2) * _PERCENT

    return Greeks(
        price=price,
        delta=delta,
        gamma=gamma,
        vega=vega,
        # Quoted per calendar day, which is how every broker screen shows it.
        theta=theta_per_year / 365.0,
        rho=rho,
    )


def put_call_parity_gap(inputs: PricingInputs) -> float:
    """``C - P - (S·e^{-qT} - K·e^{-rT})``, which must be zero.

    Parity is a no-arbitrage identity, not a property of Black-Scholes -- it holds for
    any correct European pricing model. That makes it the strongest self-check available
    without an external reference: a sign error or a misplaced discount factor in either
    formula shows up here immediately, and the test asserts it across a wide grid.
    """
    call = black_scholes_price(inputs, OptionRight.CALL)
    put = black_scholes_price(inputs, OptionRight.PUT)
    forward = inputs.spot * math.exp(-inputs.dividend_yield * inputs.time_to_expiry)
    discounted_strike = inputs.strike * math.exp(-inputs.rate * inputs.time_to_expiry)
    return call - put - (forward - discounted_strike)
