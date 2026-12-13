"""Negative-equity stop-out monitor for the CFD demo account."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from tengine.core.clock import Clock, LiveClock
from tengine.core.events import (
    AccountId,
    Event,
    ForcedPositionCloseRequested,
    OrderCancelRequested,
    OrderFilled,
    OrderId,
    Side,
)
from tengine.core.fixed import Quantity
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner, RunnerStopped

__all__ = ["MarginWatch"]

logger = logging.getLogger("tengine.stop_out")


class MarginWatch:
    """Close every position only when account equity falls below zero."""

    __slots__ = (
        "_clock",
        "_gate",
        "_interval",
        "_runner",
        "_task",
        "equity",
        "liquidations",
        "sweeps",
    )

    def __init__(
        self,
        runner: EngineRunner,
        gate: RiskGate,
        *,
        interval_seconds: float = 0.5,
        clock: Clock | None = None,
        equity: EquityRecorder | None = None,
    ) -> None:
        self.equity = equity if equity is not None else EquityRecorder()
        self._runner = runner
        self._gate = gate
        self._interval = interval_seconds
        self._clock = clock or LiveClock()
        self._task: asyncio.Task[None] | None = None
        self.sweeps = 0
        self.liquidations = 0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="cfd-stop-out")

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
                logger.exception("CFD stop-out sweep failed; continuing")

    async def sweep(self) -> list[Event]:
        """Value each account at its last known quote and stop out below zero equity."""
        self.sweeps += 1
        now = self._clock.now_ns()
        emitted: list[Event] = []

        for account_id in self._gate.books.account_ids():
            snapshot = self._gate.snapshot(account_id, now)
            if snapshot.has_stale_marks:
                # A stale or missing quote is not an executable liquidation price.
                # Defer the account until every open leg has a fresh close-side mark.
                continue
            self.equity.record(account_id, now, snapshot.equity)
            if snapshot.equity.is_negative:
                emitted.extend(await self._liquidate(account_id, now))

        return emitted

    async def _liquidate(self, account_id: AccountId, now_ns: int) -> list[Event]:
        """Cancel working orders and close positions using fresh executable quotes.

        The sweep calls this only after every open leg has a fresh quote. Longs close at
        Bid and shorts at Ask; stale or missing prices never manufacture a forced fill.
        """
        snapshot = self._gate.snapshot(account_id, now_ns)
        if snapshot.has_stale_marks:
            return []
        produced: list[Event] = []

        for working in self._gate.engine.working_orders():
            if working.account_id != account_id:
                continue
            produced.extend(
                await self._runner.submit(
                    OrderCancelRequested(
                        ts_ns=now_ns,
                        account_id=account_id,
                        order_id=working.order_id,
                    )
                )
            )

        for exposure in snapshot.positions:
            quote = self._gate.engine.last_quote(exposure.instrument_id)
            if quote is None:
                logger.error(
                    "cannot stop out %s position %s: no quote has ever been received",
                    account_id,
                    exposure.position_id,
                )
                continue

            is_long = exposure.is_long
            close = ForcedPositionCloseRequested(
                ts_ns=now_ns,
                account_id=account_id,
                order_id=OrderId(
                    "liq-"
                    + uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"tengine:stop-out:{account_id}:{exposure.position_id}:{now_ns}",
                    ).hex[:24]
                ),
                instrument_id=exposure.instrument_id,
                position_id=exposure.position_id,
                side=Side.SELL if is_long else Side.BUY,
                quantity=abs(Quantity(exposure.quantity.raw)),
                price=quote.bid if is_long else quote.ask,
            )
            outcomes = await self._runner.submit(close)
            produced.extend(outcomes)
            if any(isinstance(event, OrderFilled) for event in outcomes):
                self.liquidations += 1

        return produced
