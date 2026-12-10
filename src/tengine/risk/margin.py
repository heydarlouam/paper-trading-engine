"""Initial and maintenance margin requirements for demo accounts.

Initial margin gates new exposure and is calculated from exact notional divided by
the leverage configured in RiskPolicy (1:300 by default), rounded upward.
Maintenance margin is the equity that must remain against existing exposure; the
default demo policy requires 0.17% of long market value and 0.20% of short market
value. These rates are configurable policy settings, not regulatory requirements.

An account can remain above its maintenance requirement while having no initial
margin available for additional exposure. Buying power and margin health are therefore
separate questions.

Rounding is **up**, so fixed-point calculations never understate the required margin.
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
