"""Event bus delivery semantics."""

from __future__ import annotations

import asyncio

import pytest

from tengine.core.bus import InProcessBus
from tengine.core.events import Event, InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity


def quote(ts_ns: int) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id=InstrumentId("AAPL"),
        bid=Price.parse("1"),
        ask=Price.parse("2"),
        bid_size=Quantity.from_int(1),
        ask_size=Quantity.from_int(1),
    )


def trade(ts_ns: int) -> MarketTrade:
    return MarketTrade(
        ts_ns=ts_ns,
        instrument_id=InstrumentId("AAPL"),
        price=Price.parse("1.5"),
        size=Quantity.from_int(1),
    )


async def test_delivers_to_all_subscribers() -> None:
    bus = InProcessBus()
    first: list[Event] = []
    second: list[Event] = []

    bus.subscribe(lambda e: _collect(first, e))
    bus.subscribe(lambda e: _collect(second, e))
    await bus.publish(quote(1))

    assert len(first) == len(second) == 1


async def _collect(sink: list[Event], event: Event) -> None:
    sink.append(event)


async def test_type_filter() -> None:
    bus = InProcessBus()
    quotes: list[Event] = []
    bus.subscribe(lambda e: _collect(quotes, e), types=[MarketQuote])

    await bus.publish(quote(1))
    await bus.publish(trade(2))

    assert len(quotes) == 1
    assert isinstance(quotes[0], MarketQuote)


async def test_delivery_order_matches_subscription_order() -> None:
    """Ordered delivery is what keeps side effects deterministic."""
    bus = InProcessBus()
    order: list[str] = []

    async def make(name: str) -> None:
        order.append(name)

    bus.subscribe(lambda _e: make("a"))
    bus.subscribe(lambda _e: make("b"))
    bus.subscribe(lambda _e: make("c"))
    await bus.publish(quote(1))

    assert order == ["a", "b", "c"]


async def test_cancel_stops_delivery() -> None:
    bus = InProcessBus()
    received: list[Event] = []
    subscription = bus.subscribe(lambda e: _collect(received, e))

    await bus.publish(quote(1))
    subscription.cancel()
    await bus.publish(quote(2))

    assert len(received) == 1
    assert not subscription.active


async def test_failing_subscriber_does_not_rob_the_others() -> None:
    """All handlers run; failures surface together rather than being swallowed."""
    bus = InProcessBus()
    downstream: list[Event] = []

    async def explode(_event: Event) -> None:
        raise RuntimeError("handler failed")

    bus.subscribe(explode)
    bus.subscribe(lambda e: _collect(downstream, e))

    with pytest.raises(ExceptionGroup) as caught:
        await bus.publish(quote(1))

    assert len(downstream) == 1, "later subscriber must still receive the event"
    assert len(caught.value.exceptions) == 1


async def test_cancellation_propagates_rather_than_being_grouped() -> None:
    bus = InProcessBus()

    async def cancelled(_event: Event) -> None:
        raise asyncio.CancelledError

    bus.subscribe(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await bus.publish(quote(1))


async def test_queue_bridge_feeds_the_engine_boundary() -> None:
    bus = InProcessBus()
    queue, _subscription = bus.queue(types=[MarketQuote])

    await bus.publish(quote(1))
    await bus.publish(trade(2))
    await bus.publish(quote(3))

    assert queue.qsize() == 2
    assert queue.get_nowait().ts_ns == 1
    assert queue.get_nowait().ts_ns == 3


async def test_subscribing_during_delivery_is_safe() -> None:
    """Handlers may mutate the subscription list; delivery iterates a snapshot."""
    bus = InProcessBus()
    late: list[Event] = []

    async def subscribe_more(_event: Event) -> None:
        bus.subscribe(lambda e: _collect(late, e))

    bus.subscribe(subscribe_more)
    await bus.publish(quote(1))
    assert late == []

    await bus.publish(quote(2))
    assert len(late) == 1
