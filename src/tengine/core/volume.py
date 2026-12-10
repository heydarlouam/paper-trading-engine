"""Explicit volume-unit conversion at the market-data boundary.

Orders and fills use standard lots throughout the trading engine. Market data providers
may report displayed or traded size in underlying asset units (or provider-specific
units normalized to underlying units by their adapter). This value object is the single
conversion contract between those units and standard lots.

The instrument's contract_size is the number of underlying units represented by one
standard lot. Conversion from market units to lots rounds down so finite displayed
liquidity is never overstated.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.fixed import Quantity, Rounding, div_round

__all__ = ["InstrumentVolumeSpec"]


@dataclass(frozen=True, slots=True)
class InstrumentVolumeSpec:
    """Volume conversion rules for one instrument.

    Args:
        contract_size: Underlying market units represented by one standard lot.
    """

    contract_size: int

    def __post_init__(self) -> None:
        if isinstance(self.contract_size, bool) or not isinstance(self.contract_size, int):
            raise TypeError("contract_size must be an integer number of underlying units")
        if self.contract_size < 1:
            raise ValueError("contract_size must be at least one underlying unit")

    def market_units_to_lots(self, market_size: Quantity) -> Quantity:
        """Convert underlying market size to standard lots, rounding down.

        Rounding down is intentional: a quote or print must never advertise more
        executable liquidity than the provider actually reported.
        """
        if not isinstance(market_size, Quantity):
            raise TypeError("market_size must be a fixed-point Quantity")
        if market_size.is_negative:
            raise ValueError("market_size cannot be negative")
        return Quantity(div_round(market_size.raw, self.contract_size, Rounding.DOWN))

    def lots_to_market_units(self, lots: Quantity) -> Quantity:
        """Convert standard lots to underlying market units exactly."""
        if not isinstance(lots, Quantity):
            raise TypeError("lots must be a fixed-point Quantity")
        if lots.is_negative:
            raise ValueError("lots cannot be negative")
        return lots.times_int(self.contract_size)
