"""The working-order book: placement, priority, and re-indexing."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from tengine.core.events import OrderId, OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Price, Quantity
from tengine.engine.book import OrderBook
from tengine.oms.order import Order
from tests.support import AAPL, MSFT, order


@pytest.fixture
def book() -> OrderBook:
    return OrderBook(AAPL)


def ids(orders: Sequence[Order]) -> list[str]:
    return [str(o.order_id) for o in orders]


class TestPlacement:
    def test_limit_orders_rest_at_a_price_level(self, book: OrderBook) -> None:
        book.add(order("o1", OrderType.LIMIT, limit="99.50"))
        assert ids(book.resting(Side.BUY)) == ["o1"]
        assert book.takers() == ()
        assert book.pending_stops() == ()

    def test_market_orders_queue_as_takers(self, book: OrderBook) -> None:
        book.add(order("o1", OrderType.MARKET))
        assert ids(book.takers()) == ["o1"]
        assert book.resting(Side.BUY) == ()

    def test_untriggered_stops_are_held_apart(self, book: OrderBook) -> None:
        """A stop that has not fired must be invisible to the fill logic."""
        book.add(order("o1", OrderType.STOP, stop="98"))
        assert ids(book.pending_stops()) == ["o1"]
        assert book.takers() == ()
        assert book.resting(Side.BUY) == ()
        assert book.resting(Side.SELL) == ()

    def test_a_triggered_stop_limit_rests(self, book: OrderBook) -> None:
        book.add(order("o1", OrderType.STOP_LIMIT, stop="98", limit="97.50", triggered=True))
        assert ids(book.resting(Side.BUY)) == ["o1"]

    def test_duplicate_ids_are_refused(self, book: OrderBook) -> None:
        book.add(order("o1", OrderType.MARKET))
        with pytest.raises(ValueError, match="already on the book"):
            book.add(order("o1", OrderType.MARKET))

    def test_wrong_instrument_is_refused(self, book: OrderBook) -> None:
        """One book per instrument; a stray order would fill against the wrong market."""
        with pytest.raises(ValueError, match="but this book is for"):
            book.add(order("o1", OrderType.MARKET, instrument=MSFT))

    def test_terminal_orders_are_refused(self, book: OrderBook) -> None:
        with pytest.raises(ValueError, match="terminal status"):
            book.add(order("o1", OrderType.MARKET, status=OrderStatus.CANCELED))


class TestPriority:
    def test_bids_are_highest_price_first(self, book: OrderBook) -> None:
        for name, price in (("low", "99.00"), ("high", "101.00"), ("mid", "100.00")):
            book.add(order(name, OrderType.LIMIT, limit=price, arrival=1))
        assert ids(book.resting(Side.BUY)) == ["high", "mid", "low"]

    def test_asks_are_lowest_price_first(self, book: OrderBook) -> None:
        for name, price in (("high", "101.00"), ("low", "99.00"), ("mid", "100.00")):
            book.add(order(name, OrderType.LIMIT, side=Side.SELL, limit=price))
        assert ids(book.resting(Side.SELL)) == ["low", "mid", "high"]

    def test_same_price_is_first_in_first_out(self, book: OrderBook) -> None:
        for name, arrival in (("second", 2), ("first", 1), ("third", 3)):
            book.add(order(name, OrderType.LIMIT, limit="100", arrival=arrival))
        # Insertion order into the level, not arrival number, defines the queue -- and
        # the engine inserts in arrival order.
        assert ids(book.resting(Side.BUY)) == ["second", "first", "third"]

    def test_price_beats_time(self, book: OrderBook) -> None:
        book.add(order("early_cheap", OrderType.LIMIT, limit="99.00", arrival=1))
        book.add(order("late_rich", OrderType.LIMIT, limit="101.00", arrival=2))
        assert ids(book.resting(Side.BUY)) == ["late_rich", "early_cheap"]

    def test_takers_are_first_in_first_out(self, book: OrderBook) -> None:
        for name in ("a", "b", "c"):
            book.add(order(name, OrderType.MARKET))
        assert ids(book.takers()) == ["a", "b", "c"]

    def test_best_prices_track_the_levels(self, book: OrderBook) -> None:
        assert book.best_bid() is None and book.best_ask() is None
        book.add(order("b1", OrderType.LIMIT, limit="99.00"))
        book.add(order("b2", OrderType.LIMIT, limit="99.50"))
        book.add(order("a1", OrderType.LIMIT, side=Side.SELL, limit="100.50"))
        assert book.best_bid() == Price.parse("99.50")
        assert book.best_ask() == Price.parse("100.50")

    def test_price_levels_walks_best_first(self, book: OrderBook) -> None:
        book.add(order("b1", OrderType.LIMIT, limit="99.00"))
        book.add(order("b2", OrderType.LIMIT, limit="100.00"))
        book.add(order("b3", OrderType.LIMIT, limit="100.00"))
        levels = [(str(price), ids(orders)) for price, orders in book.price_levels(Side.BUY)]
        assert levels == [("100", ["b2", "b3"]), ("99", ["b1"])]

    def test_working_is_deterministic(self, book: OrderBook) -> None:
        """Snapshot output depends on this order being stable across runs."""
        book.add(order("m", OrderType.MARKET))
        book.add(order("b", OrderType.LIMIT, limit="99"))
        book.add(order("a", OrderType.LIMIT, side=Side.SELL, limit="101"))
        book.add(order("s", OrderType.STOP, stop="98"))
        assert ids(book.working()) == ["m", "b", "a", "s"]


class TestMutation:
    def test_a_partial_fill_keeps_position(self, book: OrderBook) -> None:
        """Re-indexing on every fill would send a partially filled order to the back."""
        first = order("first", OrderType.LIMIT, limit="100", arrival=1)
        book.add(first)
        book.add(order("second", OrderType.LIMIT, limit="100", arrival=2))

        book.update(first.with_fill(Quantity.from_int(4)))
        assert ids(book.resting(Side.BUY)) == ["first", "second"]
        held = book.get(OrderId("first"))
        assert held is not None and held.filled_quantity == Quantity.from_int(4)

    def test_price_amendment_requeues_at_the_back_of_a_limit_level(self, book: OrderBook) -> None:
        first = order("first", OrderType.LIMIT, limit="100", arrival=1)
        second = order("second", OrderType.LIMIT, limit="100", arrival=2)
        book.add(first)
        book.add(second)

        amended = first.with_amendment(
            quantity=Quantity.from_int(20),
            limit_price=Price.parse("100"),
            stop_price=None,
            time_in_force=TimeInForce.DAY,
            arrival=3,
        )
        book.update(amended)

        assert ids(book.resting(Side.BUY)) == ["second", "first"]

    def test_amended_stop_requeues_by_new_arrival(self, book: OrderBook) -> None:
        first = order("first", OrderType.STOP, stop="98", arrival=1)
        second = order("second", OrderType.STOP, stop="99", arrival=2)
        book.add(first)
        book.add(second)

        amended = first.with_amendment(
            quantity=first.quantity,
            limit_price=None,
            stop_price=Price.parse("97"),
            time_in_force=TimeInForce.DAY,
            arrival=3,
        )
        book.update(amended)

        assert ids(book.pending_stops()) == ["second", "first"]

    def test_a_completed_order_leaves_the_book(self, book: OrderBook) -> None:
        working = order("o1", OrderType.LIMIT, limit="100", quantity=10)
        book.add(working)
        book.update(working.with_fill(Quantity.from_int(10)))
        assert len(book) == 0
        assert book.get(OrderId("o1")) is None
        assert book.best_bid() is None, "the empty price level must be cleaned up"

    def test_a_cancelled_order_leaves_the_book(self, book: OrderBook) -> None:
        working = order("o1", OrderType.MARKET)
        book.add(working)
        book.update(working.with_status(OrderStatus.CANCELED))
        assert len(book) == 0
        assert book.takers() == ()

    def test_triggering_moves_a_stop_to_the_takers(self, book: OrderBook) -> None:
        stop = order("o1", OrderType.STOP, stop="98")
        book.add(stop)
        book.update(stop.as_triggered())
        assert book.pending_stops() == ()
        assert ids(book.takers()) == ["o1"]

    def test_triggering_moves_a_stop_limit_to_a_price_level(self, book: OrderBook) -> None:
        stop = order("o1", OrderType.STOP_LIMIT, stop="98", limit="97.50")
        book.add(stop)
        book.update(stop.as_triggered())
        assert book.pending_stops() == ()
        assert ids(book.resting(Side.BUY)) == ["o1"]

    def test_updating_an_unknown_order_is_an_error(self, book: OrderBook) -> None:
        with pytest.raises(KeyError, match="not on the book"):
            book.update(order("ghost", OrderType.MARKET))

    def test_remove_returns_the_order(self, book: OrderBook) -> None:
        book.add(order("o1", OrderType.LIMIT, limit="100"))
        removed = book.remove(OrderId("o1"))
        assert removed is not None and removed.order_id == OrderId("o1")
        assert book.remove(OrderId("o1")) is None
        assert len(book) == 0

    def test_emptying_a_level_removes_its_price(self, book: OrderBook) -> None:
        """A leaked empty level would make best_bid report a price nobody is quoting."""
        book.add(order("o1", OrderType.LIMIT, limit="100"))
        book.add(order("o2", OrderType.LIMIT, limit="101"))
        book.remove(OrderId("o2"))
        assert book.best_bid() == Price.parse("100")
        book.remove(OrderId("o1"))
        assert book.best_bid() is None

    def test_membership_and_length(self, book: OrderBook) -> None:
        assert OrderId("o1") not in book
        book.add(order("o1", OrderType.MARKET))
        assert OrderId("o1") in book
        assert len(book) == 1
