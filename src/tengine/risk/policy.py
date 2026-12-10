"""Risk configuration: rates, regimes, and the thresholds the margin machine uses.

Every number a regulator sets lives here rather than being spelled inline at the point
of use. That is not tidiness -- regulations change, and a rate written into three
different functions changes in two of them.

The day-trading regime
----------------------
``DayTradingRegime`` exists because of a claim this project could not verify. The source
material states that FINRA ended the $25,000 pattern-day-trader minimum-equity
requirement on 4 June 2026 via Regulatory Notice 26-10, replacing it with an
intraday-margin framework. That date is after the knowledge cutoff of the assistant that
helped build this, so it is recorded as unverified in ``docs/data-caveats.md`` and
neither reading is hardcoded.

The default is ``LEGACY_PDT`` -- the long-standing rule under FINRA 4210, which is the
one that can actually be confirmed. Switching regimes is a configuration change, so if
the premise turns out to be right it costs a flag rather than a rewrite. **Verify the
current regulation before presenting either as current.**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Final

from tengine.core.fixed import Money

__all__ = ["DayTradingRegime", "MarginState", "RiskPolicy"]

_BPS: Final = 10_000


class DayTradingRegime(Enum):
    """Which day-trading rule set applies. See the module docstring."""

    LEGACY_PDT = "legacy_pdt"
    """FINRA 4210: a pattern day trader must hold $25,000 minimum equity."""

    INTRADAY_MARGIN = "intraday_margin"
    """The claimed successor framework: no flat minimum, intraday requirements instead."""

    UNRESTRICTED = "unrestricted"
    """No day-trading restriction at all. For tests and for non-US venues."""


class MarginState(Enum):
    """The margin-call state machine.

    Ordered from healthiest to worst so comparisons read naturally and a transition can
    be classified as a deterioration or a recovery without a lookup table.
    """

    HEALTHY = "HEALTHY"
    AT_RISK = "AT_RISK"
    MARGIN_CALL = "MARGIN_CALL"
    LIQUIDATING = "LIQUIDATING"

    @property
    def severity(self) -> int:
        return _SEVERITY[self]

    @property
    def blocks_risk_increasing_orders(self) -> bool:
        """Once called, an account may reduce risk but not add to it."""
        return self.severity >= MarginState.MARGIN_CALL.severity

    def is_worse_than(self, other: MarginState) -> bool:
        return self.severity > other.severity


_SEVERITY: Final[dict[MarginState, int]] = {
    MarginState.HEALTHY: 0,
    MarginState.AT_RISK: 1,
    MarginState.MARGIN_CALL: 2,
    MarginState.LIQUIDATING: 3,
}


@dataclass(frozen=True, slots=True)
class RiskPolicy:
    """Rates and thresholds. One instance per deployment, passed to pure functions."""

    # ---- Reg-T ----------------------------------------------------------------

    leverage: int = 300
    """Fixed leverage for every demo margin account; initial margin is notional / 300."""

    initial_margin_bps: int = 34
    """Conservative ceiling in bps for the exact 1:300 initial requirement (33.333... bps)."""

    maintenance_long_bps: int = 17
    """0.17% of long market value under the 1:300 demo policy."""

    maintenance_short_bps: int = 20
    """0.20% of short market value.

    Deliberately not the 25% used for longs. FINRA 4210 sets a higher maintenance
    requirement on shorts because their loss is unbounded -- a long can only go to zero,
    a short can go to infinity. Treating both at 25% would understate the risk of
    exactly the positions that most need the margin.
    """

    day_trade_multiplier: int = 4
    """Intraday leverage for a qualifying margin account: 4x maintenance excess."""

    # ---- day trading ----------------------------------------------------------

    regime: DayTradingRegime = DayTradingRegime.LEGACY_PDT
    pdt_minimum_equity: Money = field(default_factory=lambda: Money.from_int(25_000))
    pdt_day_trade_limit: int = 3
    """Day trades allowed in a rolling five business days before the label applies."""

    # ---- margin-call machine --------------------------------------------------
    #
    # Thresholds are multiples of the *maintenance requirement*, not of exposure. That
    # is how a real call works: the question is whether equity still covers what the
    # broker requires you to keep, and the requirement already accounts for whether the
    # position is long or short.

    healthy_cushion_bps: int = 12_500
    """125%. Above this multiple of the requirement the account is healthy."""

    liquidation_cushion_bps: int = 5_000
    """50%. Below this, the position is closed out rather than called."""

    def __post_init__(self) -> None:
        for name in (
            "initial_margin_bps",
            "maintenance_long_bps",
            "maintenance_short_bps",
            "healthy_cushion_bps",
            "liquidation_cushion_bps",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} cannot be negative")
        if self.maintenance_long_bps > self.initial_margin_bps:
            raise ValueError(
                "maintenance margin above initial margin would make every new position "
                "an immediate margin call"
            )
        if self.liquidation_cushion_bps > self.healthy_cushion_bps:
            raise ValueError("the liquidation threshold must sit below the healthy one")
        if self.leverage < 1:
            raise ValueError("leverage must be at least 1x")
        if self.day_trade_multiplier < 1:
            raise ValueError("day-trade leverage cannot be below 1x")

    @property
    def enforces_pdt_minimum(self) -> bool:
        return self.regime is DayTradingRegime.LEGACY_PDT
