"""Reg-T margin requirements.

Two requirements, doing different jobs, and conflating them is the usual mistake:

* **Initial margin** (50%) is what you must put up to *open* a position. It gates new
  orders and nothing else.
* **Maintenance margin** (25% long, 30% short) is what you must keep to *hold* one.
  Falling below it is what a margin call is.

An account can therefore sit comfortably above maintenance while having no initial
margin left to open anything with, which is exactly the state a fully-invested margin
account is in, and is why buying power and margin health are separate questions.

Shorts are held to a higher maintenance rate than longs because a long can only fall to
zero while a short's loss is unbounded. Using one rate for both would understate the
requirement on precisely the positions that most need it.

Rounding is **up**, always. A requirement rounded down in the trader's favour is a
requirement the broker cannot actually meet, and the amounts here are the difference
between a call being issued and not.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.fixed import Money, Rounding, div_round
from tengine.risk.policy import RiskPolicy
from tengine.risk.snapshot import AccountSnapshot

__all__ = ["MarginRequirement", "initial_requirement", "maintenance_requirement"]


@dataclass(frozen=True, slots=True)
class MarginRequirement:
    """What an account must hold, split by side so a report can explain itself."""

    long_requirement: Money
    short_requirement: Money

    @property
    def total(self) -> Money:
        return self.long_requirement + self.short_requirement

    @property
    def is_zero(self) -> bool:
        return self.total.is_zero


def maintenance_requirement(snapshot: AccountSnapshot, policy: RiskPolicy) -> MarginRequirement:
    """Equity that must be retained to hold the current book.

    A cash account has no maintenance requirement: it borrowed nothing, so there is
    nothing to call. Its constraint is at the point of purchase instead.
    """
    if not snapshot.is_margin_account:
        return MarginRequirement(long_requirement=Money.zero(), short_requirement=Money.zero())

    return MarginRequirement(
        long_requirement=snapshot.long_market_value.scale_bps(
            policy.maintenance_long_bps, Rounding.UP
        ),
        short_requirement=snapshot.short_market_value.scale_bps(
            policy.maintenance_short_bps, Rounding.UP
        ),
    )


def initial_requirement(notional: Money, policy: RiskPolicy) -> Money:
    """Own money required to open a position of ``notional`` value."""
    if policy.leverage < 1:
        raise ValueError("leverage must be at least 1x")
    return Money(div_round(abs(notional).raw, policy.leverage, Rounding.UP))


def maintenance_excess(snapshot: AccountSnapshot, policy: RiskPolicy) -> Money:
    """Equity above the maintenance requirement. Negative means a deficiency.

    This is the figure a margin call is issued against, and the base that day-trading
    buying power is a multiple of.
    """
    return snapshot.equity - maintenance_requirement(snapshot, policy).total
