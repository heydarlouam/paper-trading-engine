"""The margin heartbeat: sweeping every account and acting on what it finds.

A background task on a fixed interval. Each beat it values every account at current
marks, classifies it, publishes a ``MarginStatusChanged`` on any transition, and submits
closing orders for accounts that have fallen into ``LIQUIDATING``.

Why a sweep rather than a check on each fill
---------------------------------------------
An account can be liquidated by a price it never traded at. Nothing about *its own*
activity changes when the market moves against a position it already holds, so a check
driven by that account's fills would never fire -- which is precisely the scenario a
margin call exists for. The heartbeat is what makes the monitor react to the market
rather than to the user.

Liquidation goes through the queue like everything else
--------------------------------------------------------
Closing orders are submitted to the runner, not applied directly. They are journalled,
risk-screened, filled, and posted exactly like a user's order, which means a forced
liquidation is auditable and reproducible on replay by the same machinery as everything
else. The gate lets them through because closing a position always reduces risk.

Positions are valued at their executable close side (Bid for longs, Ask for shorts). If any
held instrument has no fresh quote, the account is not assessed or liquidated until fresh
market data returns. A stale price must never trigger a forced close.
"""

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
    OrderId,
    Side,
)
from tengine.core.fixed import Quantity
from tengine.risk.monitor import assess
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner, RunnerStopped

__all__ = ["MarginWatch"]

logger = logging.getLogger("tengine.risk")


class MarginWatch:
    """Periodically assesses every account and liquidates the ones past saving."""

    __slots__ = (
        "_clock",
        "_gate",
        "_interval",
        "_runner",
        "_task",
        "equity",
        "liquidations",
        "sweeps",
        "transitions",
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
        self.transitions = 0
        self.liquidations = 0

    # ---- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="margin-watch")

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
                # A failure on one beat must not stop the monitor: the next beat is the
                # only thing standing between a falling account and an unbounded loss.
                logger.exception("margin sweep failed; continuing")

    # ---- the sweep ----------------------------------------------------------

    async def sweep(self) -> list[Event]:
        """Assess every account once. Returns what it emitted, for tests."""
        self.sweeps += 1
        now = self._clock.now_ns()
        emitted: list[Event] = []

        for account_id in self._gate.books.account_ids():
            snapshot = self._gate.snapshot(account_id, now)
            if snapshot.has_stale_marks:
                # A stale or missing quote is not an executable liquidation price.
                # Defer the whole account until every open leg has a fresh close-side mark.
                continue
            assessment = assess(snapshot, self._gate.policy)

            # The sweep has already valued the account, so sampling here costs nothing
            # and avoids a second timer computing the same number.
            self.equity.record(account_id, now, assessment.equity)

            change = self._gate.transition(account_id, assessment, now)
            if change is not None:
                self.transitions += 1
                emitted.append(change)
                await self._runner.bus.publish(change)
                logger.info(
                    "account %s: %s -> %s (%s)",
                    account_id,
                    change.previous,
                    change.current,
                    assessment.describe(),
                )

            if assessment.equity.is_negative:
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

        # Pending orders are not positions and incur no commission. Cancel all of them
        # before closing the live legs, including protection orders on those positions.
        for working in self._gate.engine.working_orders():
            if working.account_id != account_id:
                continue
            canceled = await self._runner.submit(
                OrderCancelRequested(
                    ts_ns=now_ns,
                    account_id=account_id,
                    order_id=working.order_id,
                )
            )
            produced.extend(canceled)

        for exposure in snapshot.positions:
            quote = self._gate.engine.last_quote(exposure.instrument_id)
            if quote is None:
                logger.error(
                    "cannot stop out %s position %s: no market quote has ever been received",
                    account_id,
                    exposure.position_id,
                )
                continue

            side = Side.SELL if exposure.is_long else Side.BUY
            close_price = quote.bid if exposure.is_long else quote.ask
            order_id = OrderId(
                "liq-"
                + uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"tengine:stop-out:{account_id}:{exposure.position_id}:{now_ns}",
                ).hex[:24]
            )
            close = ForcedPositionCloseRequested(
                ts_ns=now_ns,
                account_id=account_id,
                order_id=order_id,
                instrument_id=exposure.instrument_id,
                position_id=exposure.position_id,
                side=side,
                quantity=abs(Quantity(exposure.quantity.raw)),
                price=close_price,
            )
            outcomes = await self._runner.submit(close)
            produced.extend(outcomes)
            if outcomes:
                self.liquidations += 1

        return produced
