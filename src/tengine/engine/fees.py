"""Commission models.

Fees are computed at fill time and carried on ``OrderFilled``, so the ledger's ``FEES``
account has something real to post and the "err toward pessimistic" rule extends past
slippage into the cost of trading.

The CFD demo's fixed commission is ``PerLotFees``: USD 40 per standard lot on every
executed side. ``ZeroFees`` remains available only when a caller explicitly requests a
commission-free model (for example, in isolated tests); production startup selects
``PerLotFees``.

Fees always round **up**. A fee is a cost, and a cost rounded down in the trader's
favour is the same category of small lie as a favourable fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from tengine.core.events import Side
from tengine.core.fixed import SCALE_FACTOR, Money, Price, Quantity, Rounding, div_round

__all__ = ["BasisPointFees", "FeeModel", "PerLotFees", "PerUnitFees", "ZeroFees"]

_ZERO: Final = Money(0)
_PER_LOT_COMMISSION: Final = Money.from_int(40)


@runtime_checkable
class FeeModel(Protocol):
    """Computes the commission on one fill."""

    def compute(
        self,
        *,
        side: Side,
        price: Price,
        quantity: Quantity,
        multiplier: int = 1,
    ) -> Money:
        """Fee for this execution. Never negative -- a rebate is not modelled."""
        ...


@dataclass(frozen=True, slots=True)
class ZeroFees:
    """Explicitly selected commission-free model, mainly for isolated tests."""

    def compute(
        self,
        *,
        side: Side,
        price: Price,
        quantity: Quantity,
        multiplier: int = 1,
    ) -> Money:
        return _ZERO


@dataclass(frozen=True, slots=True)
class PerLotFees:
    """Hardcoded USD 40 per standard lot, charged separately on each fill side.

    Quantity is expressed in lots. 0.01 lot costs USD 0.40, 0.02 costs USD 0.80,
    and 1.00 costs USD 40.00. The rate is a code constant, not an account, database,
    or environment setting. Only actual fills reach this model; pending and cancelled
    orders incur no fee.
    """

    def compute(
        self,
        *,
        side: Side,
        price: Price,
        quantity: Quantity,
        multiplier: int = 1,
    ) -> Money:
        if not quantity.is_positive:
            raise ValueError("commission quantity must be positive")
        return Money(
            div_round(
                _PER_LOT_COMMISSION.raw * quantity.raw,
                SCALE_FACTOR,
                Rounding.UP,
            )
        )


@dataclass(frozen=True, slots=True)
class PerUnitFees:
    """A flat charge per share or contract.

    How options are actually priced -- roughly $0.65 per contract at most US brokers.
    The multiplier is deliberately *not* applied: the charge is per contract, not per
    underlying share, and conflating the two overstates options fees a hundredfold.
    """

    per_unit: Money
    minimum: Money = _ZERO

    def __post_init__(self) -> None:
        if self.per_unit.is_negative or self.minimum.is_negative:
            raise ValueError("fees cannot be negative")

    def compute(
        self,
        *,
        side: Side,
        price: Price,
        quantity: Quantity,
        multiplier: int = 1,
    ) -> Money:
        charged = Money(Price(self.per_unit.raw).notional(quantity, Rounding.UP, multiplier=1).raw)
        return max(charged, self.minimum)


@dataclass(frozen=True, slots=True)
class BasisPointFees:
    """A percentage of notional, which is how crypto venues charge.

    Taker fees of 5--10 bps are typical. ``minimum`` models the floor most venues apply
    so a tiny order is not free.
    """

    bps: int
    minimum: Money = _ZERO

    def __post_init__(self) -> None:
        if self.bps < 0 or self.minimum.is_negative:
            raise ValueError("fees cannot be negative")

    def compute(
        self,
        *,
        side: Side,
        price: Price,
        quantity: Quantity,
        multiplier: int = 1,
    ) -> Money:
        notional = price.notional(quantity, Rounding.UP, multiplier)
        return max(notional.scale_bps(self.bps, Rounding.UP), self.minimum)
