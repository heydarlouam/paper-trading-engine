"""Whether a position close may proceed, decided against live state.

Keeping this out of the router matters. The same decision has to be made twice:

* once in the handler, so an obviously invalid request fails fast with a clear message;
* once inside the engine's single-writer task, immediately before the order is
  journalled, so two concurrent requests cannot both pass the same check.

One implementation, two call sites is safe. Two implementations would eventually say
different things, and the one that mattered -- the second -- would be the stale one.
"""

from __future__ import annotations

from collections.abc import Iterable

from tengine.core.events import AccountId, InstrumentId, OrderType, PositionId, Side, TimeInForce
from tengine.core.fixed import Quantity
from tengine.oms.order import Order

__all__ = ["close_refusal", "pending_closing_quantity"]

_NANOS_PER_UTC_DAY = 86_400_000_000_000


def pending_closing_quantity(
    working: Iterable[Order],
    *,
    account: AccountId,
    instrument_id: InstrumentId,
    side: Side,
    position_id: PositionId | None = None,
    now_ns: int | None = None,
) -> Quantity:
    """Lots already promised to closing this position by working orders.

    A close that is resting or waiting for the next quote is still committed volume. SL/TP
    protection groups are excluded here because a new market close atomically retires that
    pair inside the runner before the close is admitted.
    """
    total = Quantity.zero()
    for order in working:
        if (
            (order.protection_group_id is None or order.order_type is OrderType.MARKET)
            and not (
                now_ns is not None
                and order.time_in_force is TimeInForce.DAY
                and now_ns >= (order.accepted_at_ns // _NANOS_PER_UTC_DAY + 1) * _NANOS_PER_UTC_DAY
            )
            and order.account_id == account
            and order.instrument_id == instrument_id
            and order.side is side
            and (position_id is None or order.position_id == position_id)
        ):
            total = total + order.leaves_quantity
    return total


def close_refusal(
    *,
    position: Quantity,
    working: Iterable[Order],
    account: AccountId,
    instrument_id: InstrumentId,
    side: Side,
    quantity: Quantity,
    position_id: PositionId | None = None,
    now_ns: int | None = None,
) -> str | None:
    """Why this close may not be submitted, or None if it may.

    The checks are ordered from "there is nothing to close" outward, because each later
    message only makes sense once the earlier ones are satisfied.
    """
    if position.is_zero:
        return f"no open position in {instrument_id}"

    open_quantity = abs(Quantity(position.raw))
    expected = Side.SELL if position.is_positive else Side.BUY
    if side is not expected:
        return f"a position of {position} lots is closed with {expected.value}, not {side.value}"
    if quantity > open_quantity:
        return f"close volume {quantity} exceeds the open position of {open_quantity} lots"

    already = pending_closing_quantity(
        working,
        account=account,
        instrument_id=instrument_id,
        side=side,
        position_id=position_id,
        now_ns=now_ns,
    )
    if already + quantity > open_quantity:
        return (
            f"{already} lots of this position are already being closed; "
            f"{open_quantity - already} remain closeable"
        )
    return None
