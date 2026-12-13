"""The margin-call state machine.

``HEALTHY → AT_RISK → MARGIN_CALL → LIQUIDATING``, and back again as the market
recovers. The classification is a pure function of a snapshot, so a scenario is written
by constructing four snapshots rather than by driving an engine through a market crash.

The thresholds are multiples of the **maintenance requirement**, not of exposure. That
is how a real call works: the question is never "how leveraged are you" in the abstract,
it is "does your equity still cover what you are required to keep", and the requirement
already knows whether a position is long or short. Using a flat percentage of exposure
would call a conservative long book at the same point as an aggressive short one.

``margin_ratio`` -- equity over gross exposure -- is computed and reported because it is
the number a trader recognises, but nothing branches on it. Reporting a figure the user
understands while deciding on the one that is actually correct is worth the small
duplication.

Recovery is symmetric and immediate: an account whose equity comes back is no longer
called. Real brokers often make a call sticky until it is met in cash, and this does
not model that -- noted here rather than left as a surprise.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.fixed import Money, Rounding, div_round
from tengine.risk.margin import MarginRequirement, initial_requirement, maintenance_requirement
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.risk.snapshot import AccountSnapshot

__all__ = ["MarginAssessment", "assess", "liquidation_shortfall"]

_BPS = 10_000


@dataclass(frozen=True, slots=True)
class MarginAssessment:
    """The verdict on an account, with the numbers behind it.

    Carrying the inputs alongside the state means a margin call can explain itself --
    "equity 4,000 against a requirement of 5,000" -- rather than arriving as a bare
    status a user has to reverse-engineer.
    """

    state: MarginState
    equity: Money
    requirement: MarginRequirement
    excess: Money
    """Equity less the requirement. Negative is a deficiency, and is the call amount."""

    margin_ratio_bps: int | None
    """Equity over gross exposure, in basis points. None when there is no exposure, because
    a ratio over nothing is undefined and must not read as zero. Reported, never branched on."""

    stale_marks: bool
    """Whether any position was valued at cost because no quote was available."""

    @property
    def is_called(self) -> bool:
        return self.state.blocks_risk_increasing_orders

    @property
    def deficiency(self) -> Money:
        """How much must be deposited to clear the call. Zero when there is none."""
        return -self.excess if self.excess.is_negative else Money.zero()

    def describe(self) -> str:
        return (
            f"{self.state.value}: equity {self.equity} against a maintenance requirement "
            f"of {self.requirement.total}"
            + (f", short by {self.deficiency}" if self.deficiency.is_positive else "")
        )


def assess(snapshot: AccountSnapshot, policy: RiskPolicy) -> MarginAssessment:
    """Classify an account's margin health."""
    requirement = maintenance_requirement(snapshot, policy)
    equity = snapshot.equity
    excess = equity - requirement.total

    return MarginAssessment(
        state=_classify(equity, requirement.total, policy),
        equity=equity,
        requirement=requirement,
        excess=excess,
        margin_ratio_bps=_ratio_bps(equity, initial_requirement(snapshot.gross_exposure, policy)),
        stale_marks=snapshot.has_stale_marks,
    )


def _classify(equity: Money, requirement: Money, policy: RiskPolicy) -> MarginState:
    """Classify equity against maintenance, including the configured liquidation floor.

    Threshold comparisons stay in integer fixed-point arithmetic. The liquidation
    boundary is inclusive: at or below the configured cushion the account is stopped
    out. With no maintenance requirement, positive or zero equity is healthy; negative
    equity remains a liquidation condition.
    """
    if equity.is_negative:
        return MarginState.LIQUIDATING
    if not requirement.is_positive:
        return MarginState.HEALTHY

    scaled_equity = equity.raw * _BPS
    scaled_requirement = requirement.raw
    if scaled_equity <= scaled_requirement * policy.liquidation_cushion_bps:
        return MarginState.LIQUIDATING
    if scaled_equity < scaled_requirement * _BPS:
        return MarginState.MARGIN_CALL
    if scaled_equity < scaled_requirement * policy.healthy_cushion_bps:
        return MarginState.AT_RISK
    return MarginState.HEALTHY


def _ratio_bps(equity: Money, exposure: Money) -> int | None:
    """Equity over exposure in basis points, or None when exposure is zero (undefined)."""
    if not exposure.is_positive:
        return None
    return div_round(equity.raw * _BPS, exposure.raw, Rounding.DOWN)


def liquidation_shortfall(assessment: MarginAssessment, policy: RiskPolicy) -> Money:
    """Market value that must be closed to bring the account back above requirement.

    Closing a position releases its maintenance requirement *and* changes equity by any
    difference from cost, so the exact amount depends on the prices achieved. This
    returns the requirement-based estimate -- deficiency divided by the maintenance rate
    -- which is what a broker's auto-liquidation targets, deliberately erring on the
    side of closing slightly too much.
    """
    if not assessment.deficiency.is_positive:
        return Money.zero()
    rate = max(policy.maintenance_long_bps, 1)
    return Money(div_round(assessment.deficiency.raw * _BPS, rate, Rounding.UP))
