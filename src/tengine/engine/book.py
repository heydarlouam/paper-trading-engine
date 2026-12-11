"""The working-order book for one instrument.

This is the *user's* book -- every order the engine is currently working -- indexed so
that "price-time priority" is a property of the data structure rather than a sort
applied hopefully at the point of use. Phase 7 turns this same index into a true
matching engine where users' orders cross each other; Phase 1 uses it to decide, when
an incoming print offers limited volume, who gets filled first.

Three homes, because live orders genuinely divide into three kinds:

* **Resting orders** -- limit and triggered stop-limit orders. They sit at a price
  level, ordered by price then arrival. A price-level map to a FIFO deque is the
  classic representation and the one an interviewer will expect to see.
* **Takers** -- market orders and triggered plain stops. They have no price to rest at,
  so they queue in arrival order for whatever the next quote offers.
* **Pending stops** -- untriggered stop and stop-limit orders. Deliberately invisible
  to the fill logic: an untriggered stop is not a live order, and treating it as one is
  a mistake that shows up as stops filling before they trigger.

Ordering
--------
Prices are kept as sorted lists of raw integers maintained with ``bisect``, one per
side, ascending. Bids iterate in reverse (highest first), asks forward (lowest first).
Insertion is O(n) in the number of *distinct price levels*, which for a paper-trading
book is small; the alternative is a third-party sorted container, and the standard
library is worth more here than the asymptotics. Phase 7's matching engine is where
that trade is worth revisiting -- along with swapping each level's deque for a
doubly-linked list, since cancelling out of the middle of a deque is O(n) too.

Determinism
-----------
Every accessor returns a tuple in a fully specified order. No iteration in this module
depends on hash ordering, and nothing here reads a clock.
"""

from __future__ import annotations

import bisect
import contextlib
from collections import deque
from collections.abc import Iterator

from tengine.core.events import InstrumentId, OrderId, Side
from tengine.core.fixed import Price
from tengine.oms.order import Order

__all__ = ["OrderBook"]

type _PlacementKey = tuple[str, str, int]
"""Identifies which index an order belongs in: (home, side, raw price)."""


class OrderBook:
    """Working orders for a single instrument, indexed for price-time priority."""

    __slots__ = (
        "_levels",
        "_orders",
        "_pending_stops",
        "_prices",
        "_takers",
        "instrument_id",
    )

    def __init__(self, instrument_id: InstrumentId) -> None:
        self.instrument_id = instrument_id
        self._orders: dict[OrderId, Order] = {}
        self._levels: dict[Side, dict[int, deque[OrderId]]] = {Side.BUY: {}, Side.SELL: {}}
        self._prices: dict[Side, list[int]] = {Side.BUY: [], Side.SELL: []}
        self._takers: deque[OrderId] = deque()
        self._pending_stops: dict[OrderId, Order] = {}

    # ---- placement ----------------------------------------------------------

    @staticmethod
    def _placement(order: Order) -> _PlacementKey:
        """Which index this order belongs in.

        Comparing keys before and after a change is what lets ``update`` skip
        re-indexing on the common path: a partial fill changes the order's quantity but
        never its home, so it costs one dictionary assignment.
        """
        if order.needs_trigger:
            return ("stop", "", 0)
        limit = order.effective_limit
        if limit is None:
            return ("taker", "", 0)
        return ("rest", order.side.value, limit.raw)

    def _place(self, order: Order) -> None:
        home, _, raw_price = self._placement(order)
        if home == "stop":
            self._pending_stops[order.order_id] = order
        elif home == "taker":
            self._takers.append(order.order_id)
        else:
            level = self._levels[order.side].get(raw_price)
            if level is None:
                level = deque()
                self._levels[order.side][raw_price] = level
                bisect.insort(self._prices[order.side], raw_price)
            level.append(order.order_id)

    def _unplace(self, order: Order) -> None:
        home, _, raw_price = self._placement(order)
        if home == "stop":
            self._pending_stops.pop(order.order_id, None)
        elif home == "taker":
            with contextlib.suppress(ValueError):  # pragma: no branch - defensive
                self._takers.remove(order.order_id)
        else:
            level = self._levels[order.side].get(raw_price)
            if level is None:  # pragma: no cover - defensive
                return
            try:
                level.remove(order.order_id)
            except ValueError:  # pragma: no cover - defensive
                return
            if not level:
                del self._levels[order.side][raw_price]
                prices = self._prices[order.side]
                index = bisect.bisect_left(prices, raw_price)
                if index < len(prices) and prices[index] == raw_price:
                    prices.pop(index)

    # ---- mutation -----------------------------------------------------------

    def add(self, order: Order) -> None:
        """Insert a new working order. Duplicate ids are a programming error, not a no-op."""
        if order.order_id in self._orders:
            raise ValueError(f"order {order.order_id} is already on the book")
        if order.instrument_id != self.instrument_id:
            raise ValueError(
                f"order {order.order_id} is for {order.instrument_id}, "
                f"but this book is for {self.instrument_id}"
            )
        if not order.is_working:
            raise ValueError(
                f"refusing to book {order.order_id} in terminal status {order.status.value}"
            )
        self._orders[order.order_id] = order
        self._place(order)

    def update(self, order: Order) -> None:
        """Replace a working order's record, re-indexing only if its home changed.

        An order that has become terminal is removed: the book holds live orders, so a
        filled or cancelled order lingering in it would be handed to the fill model on
        the next tick.
        """
        existing = self._orders.get(order.order_id)
        if existing is None:
            raise KeyError(f"order {order.order_id} is not on the book")

        if not order.is_working:
            self._unplace(existing)
            del self._orders[order.order_id]
            return

        if self._placement(existing) != self._placement(order) or existing.arrival != order.arrival:
            self._unplace(existing)
            self._place(order)
        self._orders[order.order_id] = order

        # Pending stops are stored by value, so a stop still awaiting its trigger needs
        # its stored copy refreshed too.
        if order.order_id in self._pending_stops:
            self._pending_stops[order.order_id] = order

    def remove(self, order_id: OrderId) -> Order | None:
        """Take an order off the book. Returns it, or None if it was not there."""
        existing = self._orders.pop(order_id, None)
        if existing is None:
            return None
        self._unplace(existing)
        return existing

    # ---- queries ------------------------------------------------------------

    def get(self, order_id: OrderId) -> Order | None:
        return self._orders.get(order_id)

    def __contains__(self, order_id: object) -> bool:
        return order_id in self._orders

    def __len__(self) -> int:
        return len(self._orders)

    def resting(self, side: Side) -> tuple[Order, ...]:
        """Resting orders on ``side`` in price-time priority.

        Bids are best-first (highest price), asks best-first (lowest price); within a
        level, earliest arrival first.
        """
        prices = self._prices[side]
        ordered = reversed(prices) if side.is_buy else iter(prices)
        levels = self._levels[side]
        return tuple(
            self._orders[order_id]
            for raw_price in ordered
            for order_id in levels[raw_price]
            if order_id in self._orders
        )

    def takers(self) -> tuple[Order, ...]:
        """Live orders with no price cap, in arrival order."""
        return tuple(self._orders[oid] for oid in self._takers if oid in self._orders)

    def pending_stops(self) -> tuple[Order, ...]:
        """Untriggered stops, in arrival order."""
        return tuple(self._pending_stops.values())

    def working(self) -> tuple[Order, ...]:
        """Every live order, in a deterministic order: takers, then resting, then stops."""
        return (
            self.takers() + self.resting(Side.BUY) + self.resting(Side.SELL) + self.pending_stops()
        )

    def best_bid(self) -> Price | None:
        """Highest resting buy price, or None. Used by the Phase 7 matching engine."""
        prices = self._prices[Side.BUY]
        return Price(prices[-1]) if prices else None

    def best_ask(self) -> Price | None:
        prices = self._prices[Side.SELL]
        return Price(prices[0]) if prices else None

    def price_levels(self, side: Side) -> Iterator[tuple[Price, tuple[Order, ...]]]:
        """Walk levels best-first, yielding each price and its FIFO queue."""
        prices = self._prices[side]
        ordered = reversed(prices) if side.is_buy else iter(prices)
        for raw_price in ordered:
            queue = self._levels[side][raw_price]
            orders = tuple(self._orders[oid] for oid in queue if oid in self._orders)
            if orders:
                yield Price(raw_price), orders
