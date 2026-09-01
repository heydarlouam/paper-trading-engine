"""Order lifecycle: the state machine and the order aggregate."""

from __future__ import annotations

import pytest

from tengine.core.events import OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Price, Quantity
from tengine.oms.order import Order
from tengine.oms.state_machine import (
    TRANSITIONS,
    InvalidTransition,
    can_transition,
    validate_transition,
)
from tests.support import order

TERMINAL = (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED)


class TestStateMachine:
    def test_every_status_has_a_rule(self) -> None:
        """A status missing from the table would KeyError at runtime, not fail a check."""
        assert set(TRANSITIONS) == set(OrderStatus)

    @pytest.mark.parametrize("status", TERMINAL)
    def test_terminal_states_absorb(self, status: OrderStatus) -> None:
        assert TRANSITIONS[status] == frozenset()
        for target in OrderStatus:
            assert not can_transition(status, target)

    def test_a_filled_order_cannot_be_cancelled(self) -> None:
        """The bug this whole module exists to make impossible."""
        with pytest.raises(InvalidTransition, match="FILLED to CANCELED"):
            validate_transition(OrderStatus.FILLED, OrderStatus.CANCELED)

    def test_partial_fill_is_a_legal_self_transition(self) -> None:
        """A second partial fill leaves the status unchanged but is still a transition."""
        assert can_transition(OrderStatus.PARTIALLY_FILLED, OrderStatus.PARTIALLY_FILLED)

    def test_a_partially_filled_order_cannot_be_rejected(self) -> None:
        """Rejection is a pre-execution outcome; once filled, cancellation is the only exit."""
        assert not can_transition(OrderStatus.PARTIALLY_FILLED, OrderStatus.REJECTED)

    def test_new_orders_only_accept_or_reject(self) -> None:
        assert TRANSITIONS[OrderStatus.NEW] == frozenset(
            {OrderStatus.PENDING, OrderStatus.REJECTED}
        )

    def test_error_names_the_legal_moves(self) -> None:
        with pytest.raises(InvalidTransition, match="may only become: PENDING, REJECTED"):
            validate_transition(OrderStatus.NEW, OrderStatus.FILLED)


class TestOrderProgress:
    def test_leaves_quantity_tracks_fills(self) -> None:
        working = order("o1", OrderType.LIMIT, limit="100", quantity=10)
        assert working.leaves_quantity == Quantity.from_int(10)

        partial = working.with_fill(Quantity.from_int(4))
        assert partial.leaves_quantity == Quantity.from_int(6)
        assert partial.status is OrderStatus.PARTIALLY_FILLED
        assert partial.is_working

    def test_filling_the_remainder_completes_the_order(self) -> None:
        working = order("o1", OrderType.LIMIT, limit="100", quantity=10)
        done = working.with_fill(Quantity.from_int(4)).with_fill(Quantity.from_int(6))
        assert done.status is OrderStatus.FILLED
        assert done.leaves_quantity.is_zero
        assert not done.is_working

    def test_overfilling_is_refused_not_clamped(self) -> None:
        working = order("o1", OrderType.LIMIT, limit="100", quantity=10)
        with pytest.raises(ValueError, match="exceeds"):
            working.with_fill(Quantity.from_int(11))

    def test_zero_fill_is_refused(self) -> None:
        working = order("o1", OrderType.LIMIT, limit="100")
        with pytest.raises(ValueError, match="must be positive"):
            working.with_fill(Quantity.zero())

    def test_orders_are_immutable(self) -> None:
        working = order("o1", OrderType.LIMIT, limit="100")
        with pytest.raises((AttributeError, TypeError)):
            working.status = OrderStatus.FILLED  # type: ignore[misc]

    def test_a_fill_does_not_mutate_the_original(self) -> None:
        """Replacement, not mutation: the book and the caller can hold the same object."""
        working = order("o1", OrderType.LIMIT, limit="100", quantity=10)
        working.with_fill(Quantity.from_int(4))
        assert working.filled_quantity.is_zero


class TestOrderClassification:
    def test_market_orders_have_no_price_cap(self) -> None:
        market = order("o1", OrderType.MARKET)
        assert market.effective_limit is None
        assert not market.rests_on_book
        assert not market.needs_trigger

    def test_limit_orders_rest_at_their_price(self) -> None:
        limit = order("o1", OrderType.LIMIT, limit="99.50")
        assert limit.effective_limit == Price.parse("99.50")
        assert limit.rests_on_book

    def test_an_untriggered_stop_is_not_live(self) -> None:
        stop = order("o1", OrderType.STOP, stop="98")
        assert stop.needs_trigger
        assert not stop.rests_on_book

    def test_a_triggered_stop_becomes_a_market_order(self) -> None:
        live = order("o1", OrderType.STOP, stop="98").as_triggered()
        assert not live.needs_trigger
        assert live.effective_limit is None
        assert not live.rests_on_book

    def test_a_triggered_stop_limit_becomes_a_resting_limit(self) -> None:
        live = order("o1", OrderType.STOP_LIMIT, stop="98", limit="97.50").as_triggered()
        assert not live.needs_trigger
        assert live.effective_limit == Price.parse("97.50")
        assert live.rests_on_book

    def test_triggering_a_non_stop_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="not a stop order"):
            order("o1", OrderType.LIMIT, limit="100").as_triggered()

    def test_double_triggering_is_an_error(self) -> None:
        """Silence here would let a stop fire twice and double the position."""
        live = order("o1", OrderType.STOP, stop="98").as_triggered()
        with pytest.raises(ValueError, match="already been triggered"):
            live.as_triggered()


class TestOrderIdentity:
    def test_arrival_breaks_ties_deterministically(self) -> None:
        """Two orders can share a timestamp; they cannot share an arrival number."""
        first = order("o1", OrderType.LIMIT, limit="100", arrival=1)
        second = order("o2", OrderType.LIMIT, limit="100", arrival=2)
        assert sorted([second, first], key=lambda o: o.arrival)[0] is first

    def test_orders_compare_by_value(self) -> None:
        assert order("o1", OrderType.MARKET) == order("o1", OrderType.MARKET)
        assert order("o1", OrderType.MARKET) != order("o2", OrderType.MARKET)

    def test_constructing_requires_keywords(self) -> None:
        """Positional construction of a 13-field record is how side and type get swapped."""
        with pytest.raises(TypeError):
            Order("acct", "o1", "AAPL", Side.BUY, OrderType.MARKET)  # type: ignore[misc,call-arg]

    def test_time_in_force_is_carried_through(self) -> None:
        ioc = order("o1", OrderType.MARKET, tif=TimeInForce.IOC)
        assert ioc.with_fill(Quantity.from_int(1)).time_in_force is TimeInForce.IOC
