"""The order lifecycle state machine.

Every status change in the system goes through ``validate_transition``. Centralising
it means an illegal transition is a loud error at the moment it is attempted, rather
than a corrupt order discovered three modules later -- the classic version of that bug
is a fill landing on an order that was cancelled a microsecond earlier, silently
resurrecting it.

The table below is the whole specification. Reading it top to bottom is the fastest
way to understand what can happen to an order:

* ``NEW`` is pre-acceptance and exists only inside ``EngineState.apply``. An order is
  either accepted (``PENDING``) or rejected outright.
* ``PENDING`` means working at the venue: resting on the book, queued for the next
  quote, or waiting for a stop to trigger.
* ``PARTIALLY_FILLED`` may repeat -- each additional partial fill is a self-transition,
  which is legal and must stay legal.
* The four terminal states absorb: nothing leaves them, which is what makes
  "a filled order cannot later be cancelled" a structural guarantee.
"""

from __future__ import annotations

from typing import Final

from tengine.core.events import OrderStatus

__all__ = ["TRANSITIONS", "InvalidTransition", "can_transition", "validate_transition"]


TRANSITIONS: Final[dict[OrderStatus, frozenset[OrderStatus]]] = {
    OrderStatus.NEW: frozenset({OrderStatus.PENDING, OrderStatus.REJECTED}),
    OrderStatus.PENDING: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset(
        {
            # Self-transition: a second partial fill leaves the status unchanged but is
            # a real transition, and must not be treated as an error.
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
}


class InvalidTransition(Exception):
    """Raised when a status change would violate the lifecycle."""

    def __init__(self, current: OrderStatus, requested: OrderStatus) -> None:
        self.current = current
        self.requested = requested
        allowed = sorted(status.value for status in TRANSITIONS[current])
        detail = ", ".join(allowed) if allowed else "nothing (terminal state)"
        super().__init__(
            f"cannot move an order from {current.value} to {requested.value}; "
            f"{current.value} may only become: {detail}"
        )


def can_transition(current: OrderStatus, requested: OrderStatus) -> bool:
    return requested in TRANSITIONS[current]


def validate_transition(current: OrderStatus, requested: OrderStatus) -> None:
    """Raise ``InvalidTransition`` unless the move is legal."""
    if not can_transition(current, requested):
        raise InvalidTransition(current, requested)
