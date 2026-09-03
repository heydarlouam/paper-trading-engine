"""Margin on option positions.

Options do not fit the Reg-T percentage-of-market-value rule in ``margin.py``, and the
reason is asymmetry. A long option and a short option are not the same exposure with
opposite signs:

* A **long** option cannot lose more than the premium, which is already paid. So it is
  paid for in full and has **no** maintenance requirement -- and, for equity options,
  no loan value either: you cannot borrow against it.
* A **short** option has unbounded loss on a call and loss down to zero on a put. A flat
  percentage of its *market value* would be absurd, because the market value of a
  far-out-of-the-money short is nearly nothing while its risk is not.

So the industry formula is a percentage of the **underlying**, not of the option, with
the out-of-the-money amount subtracted as relief and a floor underneath so that relief
can never reduce the requirement to nothing::

    naked call:  premium + max(20% * underlying - out_of_the_money,  10% * underlying)
    naked put:   premium + max(20% * underlying - out_of_the_money,  10% * strike)

The floor is the part worth understanding. A call struck far above the market has a
large out-of-the-money amount, and without the second term the subtraction would drive
the requirement to zero on exactly the position whose risk is a gap opening -- the
position that killed accounts in every volatility event on record. The put's floor is a
percentage of the *strike* rather than the underlying because a put's worst case is the
stock going to zero, which is bounded by the strike.

Covered positions are the other half. A short call against shares already held is not a
naked short at all: the delivery obligation is satisfied by stock the account owns, so
it carries no requirement of its own. A cash-secured put is the same idea from the other
side -- the cash to buy the stock is already set aside.

Everything here rounds **up**, as in ``margin.py``: a requirement rounded in the
trader's favour is one the broker cannot meet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.options.contracts import OptionContract, OptionRight

__all__ = [
    "NAKED_FLOOR_BPS",
    "NAKED_UNDERLYING_BPS",
    "OptionMarginRequirement",
    "option_margin",
]

NAKED_UNDERLYING_BPS: Final = 2_000
"""20% of the underlying, the headline rate for a naked short."""

NAKED_FLOOR_BPS: Final = 1_000
"""10%, the floor that out-of-the-money relief may never dig below."""

_UP: Final = Rounding.UP
_ACCOUNTING: Final = Rounding.HALF_EVEN
_NO_QUANTITY: Final = Quantity(0)


@dataclass(frozen=True, slots=True)
class OptionMarginRequirement:
    """A requirement and the reason for it.

    ``basis`` is carried because "you need \\$4,300" is not an answer a trader can act
    on, and because an unexplained margin number is the single most common support
    question a broker gets.
    """

    requirement: Money
    basis: str

    @property
    def is_zero(self) -> bool:
        return self.requirement.is_zero


def option_margin(
    contract: OptionContract,
    quantity: Quantity,
    *,
    spot: Price,
    premium: Price,
    shares_held: Quantity = _NO_QUANTITY,
    cash_available: Money | None = None,
) -> OptionMarginRequirement:
    """Margin required to hold ``quantity`` contracts.

    ``quantity`` is signed: positive long, negative short. ``premium`` is the option's
    current mark, not what was paid for it -- the requirement tracks what it would cost
    to buy the position back today.
    """
    if quantity.is_zero:
        return OptionMarginRequirement(Money.zero(), "flat")

    contracts = abs(quantity)
    multiplier = contract.multiplier

    if quantity.is_positive:
        # Paid for in full, and there is nothing further to require: the most that can
        # be lost is the premium, and that money has already left the account.
        return OptionMarginRequirement(Money.zero(), "long option, paid in full")

    shares_owed = contracts.times_int(multiplier)

    if contract.right is OptionRight.CALL and shares_held >= shares_owed:
        return OptionMarginRequirement(Money.zero(), "covered call: the shares are already held")

    strike_value = contract.strike.notional(contracts, _ACCOUNTING, multiplier)

    if (
        contract.right is OptionRight.PUT
        and cash_available is not None
        and cash_available >= strike_value
    ):
        return OptionMarginRequirement(
            Money.zero(), "cash-secured put: the strike is already funded"
        )

    underlying_value = spot.notional(contracts, _ACCOUNTING, multiplier)
    premium_value = premium.notional(contracts, _ACCOUNTING, multiplier)

    # How far out of the money, in cash. This is relief, and it is why a far OTM short
    # requires less than an at-the-money one.
    if contract.right is OptionRight.CALL:
        out_of_the_money = _spread(contract.strike, spot, contracts, multiplier)
        floor_base = underlying_value
        floor_label = "10% of the underlying"
    else:
        out_of_the_money = _spread(spot, contract.strike, contracts, multiplier)
        floor_base = strike_value
        floor_label = "10% of the strike"

    relieved = underlying_value.scale_bps(NAKED_UNDERLYING_BPS, _UP) - out_of_the_money
    floor = floor_base.scale_bps(NAKED_FLOOR_BPS, _UP)

    if relieved > floor:
        risk_charge, basis = relieved, "20% of the underlying less the out-of-the-money amount"
    else:
        risk_charge, basis = floor, floor_label

    # Relief can exceed the 20% charge outright for a very far out-of-the-money short,
    # making ``relieved`` negative. The floor already handles it -- this only guards the
    # arithmetic from ever producing a negative requirement.
    if risk_charge.is_negative:
        risk_charge = Money.zero()

    naked = "naked call" if contract.right is OptionRight.CALL else "naked put"
    return OptionMarginRequirement(
        requirement=premium_value + risk_charge,
        basis=f"{naked}: premium plus {basis}",
    )


def _spread(higher: Price, lower: Price, contracts: Quantity, multiplier: int) -> Money:
    """``max(higher - lower, 0)`` as cash. Zero when in the money."""
    difference = Price(max(higher.raw - lower.raw, 0))
    return difference.notional(contracts, _ACCOUNTING, multiplier)
