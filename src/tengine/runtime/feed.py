"""Pumping market data into the engine.

The Phase 5 acceptance criterion is that the same engine code path runs live and replay,
unmodified. This module is where that is made literal: **one** pump, consuming an
``AsyncIterator[MarketEvent]``, with no knowledge of where the events came from.

A synthetic generator, a recorded journal, and a Binance socket all become the same
iterator before this sees them. There is no ``if live:`` anywhere below, and there is no
second pump for the live case -- which is the point. If backtest and live shared only an
*interface* but had separate drivers, the two would drift, and the drift would show up as
a strategy that behaves differently in production for reasons nobody can reproduce.

``paced`` is the one adapter needed to make that true: it turns a finite synchronous
source into an async one, spacing events out so a replay does not finish in a
millisecond. A live feed needs no such thing -- the network paces it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from tengine.core.clock import Clock, LiveClock
from tengine.marketdata.adapters.base import MarketDataSource
from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.staleness import StalenessTracker
from tengine.marketdata.store import MarketDataStore
from tengine.runtime.runner import EngineRunner, RunnerStopped

__all__ = ["MarketDataPump", "paced", "repeating"]

logger = logging.getLogger("tengine.marketdata")


async def paced(
    source: MarketDataSource, *, interval_seconds: float = 1.0
) -> AsyncIterator[MarketEvent]:
    """Turn a finite synchronous source into an async stream at a fixed rate.

    The adapter that lets replay and synthetic data reach the same pump a live socket
    does. Set ``interval_seconds`` to zero to run a replay as fast as the engine can
    take it, which is what a backtest wants.
    """
    for event in source.stream():
        if interval_seconds > 0:
            await asyncio.sleep(interval_seconds)
        yield event


async def repeating(
    source: MarketDataSource, *, interval_seconds: float = 1.0
) -> AsyncIterator[MarketEvent]:
    """``paced``, looping forever. A demo deployment should not fall silent overnight."""
    while True:
        async for event in paced(source, interval_seconds=interval_seconds):
            yield event


class MarketDataPump:
    """Feeds an async stream of market events into the runner.

    Also the natural place to observe the stream, since everything passes through here
    exactly once: staleness is tracked and, optionally, every event is written to the
    columnar store on its way past.
    """

    __slots__ = (
        "_clock",
        "_events",
        "_task",
        "published",
        "reject_stale",
        "runner",
        "staleness",
        "store",
    )

    def __init__(
        self,
        runner: EngineRunner,
        events: AsyncIterator[MarketEvent],
        *,
        staleness: StalenessTracker | None = None,
        store: MarketDataStore | None = None,
        clock: Clock | None = None,
        reject_stale: bool = False,
    ) -> None:
        self.runner = runner
        self._events = events
        self.staleness = staleness if staleness is not None else StalenessTracker()
        self.store = store
        self._clock = clock or LiveClock()
        self.reject_stale = reject_stale
        self._task: asyncio.Task[None] | None = None
        self.published = 0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="market-data-pump")

    async def join(self) -> None:
        """Wait until the stream is exhausted.

        Only meaningful for a finite source -- a recording, or a scripted transport in a
        test. A live feed never ends, which is why this is not part of the normal
        lifecycle: the counterpart for that case is ``stop``.

        It exists because ``EngineRunner.drain`` is not enough on its own: draining an
        *empty* queue returns without yielding to the event loop, so a test that drains
        before the pump has published anything sees nothing and concludes, wrongly, that
        nothing happened.
        """
        if self._task is not None:
            await self._task

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run(self) -> None:
        try:
            async for event in self._events:
                await self._publish(event)
        except asyncio.CancelledError:
            raise
        except RunnerStopped:
            return
        except Exception:
            # The stream itself failed in a way the adapter's own reconnection did not
            # handle. Log it rather than dying silently: the feed being down is the sort
            # of thing that otherwise shows up as "why has nothing filled since 3am".
            logger.exception("market data pump stopped unexpectedly")

    async def _publish(self, event: MarketEvent) -> None:
        if self.store is not None:
            self.store.record([event])

        if self.reject_stale:
            age_ns = self._clock.now_ns() - event.ts_ns
            if abs(age_ns) > self.staleness.threshold_ns:
                # A genuinely old quote is useful evidence that this symbol has gone
                # stale, but a future-dated quote is invalid and must never make the
                # health tracker report a fresh market that the engine rejected.
                if age_ns > 0:
                    self.staleness.observe(event)
                logger.warning(
                    "dropping stale or future market event for %s (age %d ns)",
                    event.instrument_id,
                    age_ns,
                )
                return

        self.staleness.observe(event)

        try:
            await self.runner.submit(event)
        except RunnerStopped:
            raise
        except Exception:
            # One bad tick must not take the market offline. The engine journals what it
            # accepted, so the gap is visible after the fact.
            logger.exception("engine rejected a market event; continuing")
            return
        self.published += 1
