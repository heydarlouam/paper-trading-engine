"""Slippage models.

The single most common way a paper-trading engine lies to its user is by filling at
the price the user asked for. Real executions pay the spread, move the market against
themselves in proportion to their size, and land on a tick boundary that is never in
the trader's favour. A simulator that skips this reports *positive* slippage and
flatters every strategy run through it.

So slippage here is always adverse, never symmetric, and is composed of the three
terms the architecture spec calls for:

* **baseline** -- a flat cost in basis points, standing in for the half-spread and
  fees of crossing;
* **impact** -- scaled by how much of the displayed size the order consumes, so a
  child order that takes the whole offer pays materially more than one that takes a
  sliver of it;
* **per-unit tick** -- a flat cash amount per unit (~$0.01), which dominates for
  cheap instruments where a basis-point charge rounds to nothing.

All three are computed in integers. Every rounding decision is ``UP`` on the *penalty*,
which is adverse in both directions because the penalty is a magnitude that then gets
added for a buy and subtracted for a sell.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from tengine.core.events import Side
from tengine.core.fixed import SCALE_FACTOR, Price, Quantity, Rounding, div_round

__all__ = ["NoSlippage", "SlippageModel", "SpreadImpactSlippage"]

_ONE_CENT: Final = Price(SCALE_FACTOR // 100)


@runtime_checkable
class SlippageModel(Protocol):
    """Adjusts a reference price into the price actually paid or received."""

    def apply(
        self,
        *,
        side: Side,
        reference: Price,
        quantity: Quantity,
        available: Quantity,
    ) -> Price:
        """Return the executed price.

        ``reference`` is the touch being taken (the ask for a buy, the bid for a sell,
        or a trade print). ``available`` is the size displayed there, used to scale
        market impact by participation rate.
        """
        ...


@dataclass(frozen=True, slots=True)
class NoSlippage:
    """Fills exactly at the reference price.

    Used by golden tests that isolate matching logic from pricing, so a change to the
    slippage constants does not churn every expected fill in the fixture suite. Never
    appropriate as a production default -- see the module docstring.
    """

    def apply(
        self,
        *,
        side: Side,
        reference: Price,
        quantity: Quantity,
        available: Quantity,
    ) -> Price:
        return reference


@dataclass(frozen=True, slots=True)
class SpreadImpactSlippage:
    """Baseline + participation-scaled impact + a flat per-unit tick.

    Defaults sit at the conservative end of the 0.05--0.10% band the spec calls for:
    5 bps baseline plus up to 5 bps more for an order that consumes the entire
    displayed size, and one cent per unit.
    """

    base_bps: int = 5
    """Flat cost of crossing, in basis points (5 bps = 0.05%)."""

    impact_bps: int = 5
    """Additional basis points charged at 100% participation, scaled down below that."""

    per_unit: Price = _ONE_CENT
    """Flat cash penalty per unit, for instruments where basis points round to nothing."""

    def __post_init__(self) -> None:
        if self.base_bps < 0 or self.impact_bps < 0:
            raise ValueError("slippage in basis points cannot be negative")
        if self.per_unit.is_negative:
            raise ValueError("per-unit slippage cannot be negative")

    def _participation_bps(self, quantity: Quantity, available: Quantity) -> int:
        """Impact component, scaled by the fraction of displayed size consumed.

        An unknown or exhausted displayed size is treated as full participation: if we
        cannot see how deep the book is, assuming the order is large is the pessimistic
        reading, and pessimism is the house style.
        """
        if self.impact_bps == 0:
            return 0
        if not available.is_positive:
            return self.impact_bps
        if quantity >= available:
            return self.impact_bps
        return div_round(self.impact_bps * quantity.raw, available.raw, Rounding.UP)

    def apply(
        self,
        *,
        side: Side,
        reference: Price,
        quantity: Quantity,
        available: Quantity,
    ) -> Price:
        total_bps = self.base_bps + self._participation_bps(quantity, available)

        # Rounding UP on a magnitude is adverse regardless of direction, because the
        # magnitude is added for a buy and subtracted for a sell.
        penalty = Price(abs(reference.raw)).scale_bps(total_bps, Rounding.UP) + self.per_unit

        if side.is_buy:
            return reference + penalty

        # A sell cannot be pushed through zero. Instruments this cheap do not exist in
        # practice, but clamping keeps the invariant "prices are non-negative" true
        # without a downstream caller having to know about it.
        return Price(max(0, reference.raw - penalty.raw))
