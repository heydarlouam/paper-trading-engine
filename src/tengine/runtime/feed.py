"""Pumping a market-data source into the engine.

A background task that walks a ``MarketDataSource`` and submits each event to the
runner, pacing itself with ``asyncio.sleep``. It exists so a deployed demo has a live
market without anyone having to poke it, and so the Phase 5 live adapters have a shape
to slot into: they will replace the *source*, not this loop.

Two things it deliberately does not do. It does not read the clock to timestamp events
-- the source supplies timestamps, so replaying recorded data reproduces the original
timing rather than the wall time of the replay. And it does not stop on an error from a
single event, because one malformed tick should not take the market offline.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator

from tengine.marketdata.adapters.base import MarketDataSource
from tengine.marketdata.canonical import MarketEvent
from tengine.runtime.runner import EngineRunner, RunnerStopped

__all__ = ["MarketDataPump"]


class MarketDataPump:
    """Streams a deterministic source into the runner at a fixed rate."""

    __slots__ = ("_interval", "_loop_forever", "_source", "_task", "published", "runner")

    def __init__(
        self,
        runner: EngineRunner,
        source: MarketDataSource,
        *,
        interval_seconds: float = 1.0,
        loop_forever: bool = True,
    ) -> None:
        self.runner = runner
        self._source = source
        self._interval = interval_seconds
        self._loop_forever = loop_forever
        self._task: asyncio.Task[None] | None = None
        self.published = 0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="market-data-pump")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run(self) -> None:
        while True:
            for event in self._events():
                await asyncio.sleep(self._interval)
                try:
                    await self.runner.submit(event)
                except RunnerStopped:
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # One bad tick must not take the market down. The engine journals
                    # what it accepted, so the gap is visible after the fact.
                    continue
                self.published += 1
            if not self._loop_forever:
                return

    def _events(self) -> Iterator[MarketEvent]:
        return self._source.stream()
