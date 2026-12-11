"""Timer-driven DAY order expiry, independent of market and margin monitoring."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from tengine.core.clock import Clock, LiveClock
from tengine.core.events import Event, OrderExpirySweep, TimeInForce
from tengine.runtime.runner import EngineRunner, RunnerStopped

__all__ = ["OrderExpiryWatch"]

logger = logging.getLogger("tengine.orders")
_NANOS_PER_UTC_DAY = 86_400_000_000_000


class OrderExpiryWatch:
    """Expire DAY orders at UTC midnight even when a market has no incoming ticks."""

    __slots__ = ("_clock", "_interval", "_runner", "_task", "expired", "sweeps")

    def __init__(
        self,
        runner: EngineRunner,
        *,
        interval_seconds: float = 1.0,
        clock: Clock | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._runner = runner
        self._interval = interval_seconds
        self._clock = clock or LiveClock()
        self._task: asyncio.Task[None] | None = None
        self.sweeps = 0
        self.expired = 0

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("order expiry watch is already running")
        await self.sweep()
        self._task = asyncio.create_task(self._run(), name="order-expiry-watch")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except RunnerStopped:
                return
            except Exception:
                logger.exception("DAY order expiry sweep failed; continuing")

    async def sweep(self) -> list[Event]:
        """Expire all due DAY orders once; safe to call repeatedly and after recovery."""
        now = self._clock.now_ns()
        due = any(
            order.time_in_force is TimeInForce.DAY
            and now >= (order.accepted_at_ns // _NANOS_PER_UTC_DAY + 1) * _NANOS_PER_UTC_DAY
            for order in self._runner.engine.working_orders()
        )
        if not due:
            return []
        self.sweeps += 1
        emitted = await self._runner.submit(OrderExpirySweep(ts_ns=now))
        self.expired += len(emitted)
        return emitted
