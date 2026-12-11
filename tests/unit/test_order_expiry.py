"""The independent DAY-order expiry heartbeat."""

from __future__ import annotations

from pathlib import Path

import pytest_asyncio

from tengine.core.bus import InProcessBus
from tengine.core.clock import ManualClock
from tengine.core.events import OrderExpired, OrderId, OrderType, TimeInForce
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.runtime.order_expiry import OrderExpiryWatch
from tengine.runtime.runner import EngineRunner
from tests.support import submit


@pytest_asyncio.fixture
async def runner(tmp_path: Path):
    journal = EventJournal(tmp_path / "journal.jsonl")
    instance = EngineRunner(
        engine=EngineState(),
        books=Bookkeeper(),
        journal=journal,
        bus=InProcessBus(),
        session_factory=None,
    )
    await instance.start()
    yield instance
    await instance.stop()
    journal.close()


async def test_watch_expires_due_day_order_without_market_data(runner: EngineRunner) -> None:
    day_ns = 86_400_000_000_000
    accepted_at = day_ns + 3_600_000_000_000
    clock = ManualClock(accepted_at)
    await runner.submit(
        submit(
            accepted_at,
            "day-order",
            OrderType.LIMIT,
            limit="50",
            tif=TimeInForce.DAY,
        )
    )
    clock.advance_to(2 * day_ns)

    watch = OrderExpiryWatch(runner, clock=clock)
    emitted = await watch.sweep()

    assert len(emitted) == 1
    assert isinstance(emitted[0], OrderExpired)
    assert emitted[0].order_id == OrderId("day-order")
    assert runner.engine.order(OrderId("day-order")) is None
    assert watch.expired == 1


async def test_watch_does_not_expire_before_utc_midnight(runner: EngineRunner) -> None:
    day_ns = 86_400_000_000_000
    accepted_at = day_ns + 3_600_000_000_000
    clock = ManualClock(accepted_at)
    await runner.submit(
        submit(
            accepted_at,
            "not-yet",
            OrderType.LIMIT,
            limit="50",
            tif=TimeInForce.DAY,
        )
    )
    clock.advance_to(2 * day_ns - 1)

    watch = OrderExpiryWatch(runner, clock=clock)
    assert await watch.sweep() == []
    assert runner.engine.order(OrderId("not-yet")) is not None


async def test_watch_leaves_gtc_orders_working(runner: EngineRunner) -> None:
    day_ns = 86_400_000_000_000
    accepted_at = day_ns
    clock = ManualClock(accepted_at)
    await runner.submit(
        submit(
            accepted_at,
            "gtc-order",
            OrderType.LIMIT,
            limit="50",
            tif=TimeInForce.GTC,
        )
    )
    clock.advance_to(10 * day_ns)

    watch = OrderExpiryWatch(runner, clock=clock)
    assert await watch.sweep() == []
    assert runner.engine.order(OrderId("gtc-order")) is not None
