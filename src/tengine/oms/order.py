"""The order aggregate.

An ``Order`` is an immutable snapshot of one order's terms and progress. Mutation is
by replacement (``with_fill``, ``with_status``, ``as_triggered``), each of which routes
its status change through ``state_machine.validate_transition``.

Immutability is not stylistic here. The engine core keeps orders in dictionaries that
are snapshotted, replayed, and compared for equality in golden tests; a mutable order
shared between the book's price-level index and the order index would let one caller's
edit silently rewrite what another already read. Replacement makes every change a
visible assignment.

``arrival`` is the tiebreaker that makes "time priority" concrete. Wall-clock
timestamps cannot serve: two orders can share a nanosecond, and replayed events reuse
recorded timestamps. A monotonic arrival counter assigned by the engine is unique,
deterministic, and reproduces exactly on replay.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final

from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderId,
    OrderStatus,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Price, Quantity
from tengine.oms.state_machine import validate_transition

__all__ = ["Order"]

_NOTHING_FILLED: Final = Quantity(0)


@dataclass(frozen=True, slots=True, kw_only=True)
class Order:
    """One order's terms and its progress toward completion."""

    account_id: AccountId
    order_id: OrderId
    instrument_id: InstrumentId
    side: Side
    order_type: OrderType
    quantity: Quantity
    time_in_force: TimeInForce
    arrival: int
    """Monotonic sequence assigned at acceptance. The FIFO tiebreaker within a price level."""

    accepted_at_ns: int = 0
    """UTC epoch nanoseconds when accepted; anchors deterministic DAY expiry."""

    protection_group_id: str | None = None
    """Shared identity for the SL/TP pair protecting this position."""

    limit_price: Price | None = None
    stop_price: Price | None = None
    position_id: PositionId | None = None
    """Target position for a reduce-only order; absent for a new independent leg."""
    status: OrderStatus = OrderStatus.NEW
    filled_quantity: Quantity = _NOTHING_FILLED
    triggered: bool = False
    """Whether a stop order's trigger has fired. Always True for non-stop orders."""

    # ---- derived ------------------------------------------------------------

    @property
    def leaves_quantity(self) -> Quantity:
        """Quantity still to be filled."""
        return self.quantity - self.filled_quantity

    @property
    def is_working(self) -> bool:
        """Whether the order can still receive fills."""
        return not self.status.is_terminal

    @property
    def is_stop(self) -> bool:
        return self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)

    @property
    def needs_trigger(self) -> bool:
        """A stop that has not yet fired. Such orders are invisible to the fill logic."""
        return self.is_stop and not self.triggered

    @property
    def effective_limit(self) -> Price | None:
        """The price cap once the order is live.

        A triggered STOP becomes a market order (no cap); a triggered STOP_LIMIT becomes
        a limit order at its limit price. Untriggered stops have no effective limit
        because they are not live at all.
        """
        if self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT):
            return self.limit_price
        return None

    @property
    def rests_on_book(self) -> bool:
        """Whether the order sits at a price level rather than queuing for the next quote.

        Only live orders with a price cap rest. Market orders and triggered plain stops
        have no price to rest at -- they take whatever the next quote offers.
        """
        return not self.needs_trigger and self.effective_limit is not None

    # ---- transitions --------------------------------------------------------

    def with_status(self, status: OrderStatus) -> Order:
        validate_transition(self.status, status)
        return replace(self, status=status)

    def as_triggered(self) -> Order:
        """Mark a stop's trigger as fired. Idempotent by assertion, not by silence."""
        if not self.is_stop:
            raise ValueError(f"{self.order_id} is not a stop order and cannot be triggered")
        if self.triggered:
            raise ValueError(f"{self.order_id} has already been triggered")
        return replace(self, triggered=True)

    def with_amendment(
        self,
        *,
        quantity: Quantity,
        limit_price: Price | None,
        stop_price: Price | None,
        time_in_force: TimeInForce,
        arrival: int | None = None,
        accepted_at_ns: int | None = None,
    ) -> Order:
        """Replace mutable terms while preserving identity and filled history."""
        if not quantity.is_positive:
            raise ValueError("amended quantity must be positive")
        if quantity < self.filled_quantity:
            raise ValueError("amended quantity cannot be below already-filled quantity")
        needs_limit = self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        needs_stop = self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
        if needs_limit != (limit_price is not None):
            raise ValueError(f"{self.order_type.value} order has invalid limit-price fields")
        if needs_stop != (stop_price is not None):
            raise ValueError(f"{self.order_type.value} order has invalid stop-price fields")
        if limit_price is not None and not limit_price.is_positive:
            raise ValueError("amended limit price must be positive")
        if stop_price is not None and not stop_price.is_positive:
            raise ValueError("amended stop price must be positive")
        if self.is_stop and self.triggered and stop_price != self.stop_price:
            raise ValueError("a triggered stop order's trigger price can no longer be amended")
        return replace(
            self,
            quantity=quantity,
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=time_in_force,
            arrival=self.arrival if arrival is None else arrival,
            accepted_at_ns=(self.accepted_at_ns if accepted_at_ns is None else accepted_at_ns),
        )

    def with_fill(self, quantity: Quantity) -> Order:
        """Apply a fill of ``quantity``, advancing the status accordingly.

        Overfilling is refused rather than clamped: a fill model that produces more than
        the remaining quantity has a bug, and clamping would hide it behind plausible
        numbers.
        """
        if not quantity.is_positive:
            raise ValueError(f"fill quantity must be positive, got {quantity}")
        if quantity > self.leaves_quantity:
            raise ValueError(
                f"fill of {quantity} exceeds {self.leaves_quantity} remaining on {self.order_id}"
            )

        filled = self.filled_quantity + quantity
        status = OrderStatus.FILLED if filled == self.quantity else OrderStatus.PARTIALLY_FILLED
        validate_transition(self.status, status)
        return replace(self, filled_quantity=filled, status=status)
