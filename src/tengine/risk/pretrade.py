"""Pre-trade risk: may this order be accepted at all?

The engine validates an order's *shape* -- a limit order needs a limit price, a quantity
must be positive. This validates whether the account can afford it. The two are
deliberately separate: shape is a property of the order, affordability is a property of
the account at this instant, and only one of them needs to know what money is.

What counts as risk-reducing
----------------------------
An account under a margin call may still trade, but only in the direction that helps.
That distinction has to be made carefully, because "sell" is not the same as "reduce":
selling when flat opens a short, which increases risk. The test is whether the order
moves the position *towards* zero, which is what ``_reduces_risk`` computes.

Getting this wrong in the permissive direction lets a called account dig deeper; getting
it wrong in the strict direction traps a trader in a position they are trying to escape,
which is worse. Hence the explicit case analysis rather than a sign check.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tengine.core.events import InstrumentId, OrderSubmitted, Side
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.risk.buying_power import BuyingPowerKind, buying_power
from tengine.risk.monitor import MarginAssessment
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.risk.snapshot import AccountSnapshot

__all__ = ["RiskDecision", "evaluate", "liquidation_orders"]

_NOTHING: Final = Money.zero()


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Whether an order may proceed, and why not if it may not."""

    allowed: bool
    reason: str = ""
    required: Money = _NOTHING
    available: Money = _NOTHING

    @classmethod
    def allow(cls) -> RiskDecision:
        return cls(allowed=True)

    @classmethod
    def refuse(
        cls, reason: str, *, required: Money | None = None, available: Money | None = None
    ) -> RiskDecision:
        return cls(
            allowed=False,
            reason=reason,
            required=required if required is not None else _NOTHING,
            available=available if available is not None else _NOTHING,
        )


def evaluate(
    order: OrderSubmitted,
    snapshot: AccountSnapshot,
    policy: RiskPolicy,
    assessment: MarginAssessment,
    *,
    reference_price: Price | None = None,
    multiplier: int = 1,
) -> RiskDecision:
    """Decide whether ``order`` may be accepted.

    ``reference_price`` is what the order is expected to cost per unit -- the limit
    price, or the current quote for a market order. Without it a market order's cost is
    unknowable, and the honest response is to let it through rather than to invent a
    number: the engine will not fill it until a quote arrives, and the margin monitor
    catches the account on the next heartbeat if it turns out to be too large.
    """
    reducing = _reduces_risk(order, snapshot)

    if assessment.state.blocks_risk_increasing_orders and not reducing:
        return RiskDecision.refuse(
            f"account is in {assessment.state.value} and may only reduce risk: "
            f"{assessment.describe()}"
        )

    if reducing:
        # Closing never needs buying power. Refusing it would trap a trader in the
        # position they are trying to get out of, which is the opposite of risk control.
        return RiskDecision.allow()

    price = reference_price if reference_price is not None else order.limit_price
    if price is None:
        return RiskDecision.allow()

    # Checked before affordability, deliberately. A cash account cannot short at any
    # size, so "insufficient buying power" would be true but useless -- it sends the
    # user to deposit money that would not help. The structural refusal is the
    # informative one, so it comes first.
    if _opens_a_short(order, snapshot) and not snapshot.is_margin_account:
        return RiskDecision.refuse(
            "short selling requires a margin account: a cash account cannot borrow stock"
        )

    notional = price.notional(order.quantity, Rounding.UP, multiplier)
    kind = BuyingPowerKind.OVERNIGHT if snapshot.is_margin_account else BuyingPowerKind.CASH
    available = buying_power(snapshot, policy, kind)

    if notional > available:
        return RiskDecision.refuse(
            f"insufficient buying power: {order.side.value} {order.quantity} needs "
            f"{notional} but only {available} is available",
            required=notional,
            available=available,
        )

    return RiskDecision.allow()


def _position_in(snapshot: AccountSnapshot, instrument_id: InstrumentId) -> Quantity:
    for exposure in snapshot.positions:
        if exposure.instrument_id == instrument_id:
            return Quantity(exposure.quantity.raw)
    return Quantity.zero()


def _reduces_risk(order: OrderSubmitted, snapshot: AccountSnapshot) -> bool:
    """Whether this order moves the position towards flat.

    A sell against a long reduces; a sell when flat or already short does not, because
    it opens or deepens a short. Only the portion that closes counts, so an order larger
    than the position is *not* treated as reducing -- it flips, and the far side is new
    exposure the account may not be able to carry.
    """
    held = _position_in(snapshot, order.instrument_id)
    if held.is_zero:
        return False

    closing = (held.is_positive and order.side is Side.SELL) or (
        held.is_negative and order.side is Side.BUY
    )
    return closing and order.quantity <= abs(held)


def _opens_a_short(order: OrderSubmitted, snapshot: AccountSnapshot) -> bool:
    if order.side is not Side.SELL:
        return False
    held = _position_in(snapshot, order.instrument_id)
    return order.quantity > held if held.is_positive else True


def liquidation_orders(
    snapshot: AccountSnapshot, assessment: MarginAssessment
) -> tuple[tuple[InstrumentId, Side, Quantity], ...]:
    """Positions to close, largest exposure first, until the deficiency is covered.

    Largest-first because it reaches the target in the fewest fills, and each fill pays
    the spread. Real brokers vary -- some liquidate most-liquid-first, some pro-rata --
    and the choice is a policy question rather than a correctness one.
    """
    if assessment.state is not MarginState.LIQUIDATING:
        return ()

    ordered = sorted(
        snapshot.positions,
        key=lambda exposure: (-exposure.market_value.raw, str(exposure.instrument_id)),
    )

    closing: list[tuple[InstrumentId, Side, Quantity]] = []
    still_needed = assessment.deficiency
    for exposure in ordered:
        if not still_needed.is_positive:
            break
        closing.append(
            (
                exposure.instrument_id,
                Side.SELL if exposure.is_long else Side.BUY,
                abs(Quantity(exposure.quantity.raw)),
            )
        )
        still_needed = still_needed - exposure.market_value
    return tuple(closing)
