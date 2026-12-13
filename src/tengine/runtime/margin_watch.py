"""Maintenance-threshold stop-out monitor for the CFD demo account."""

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
    MarketQuote,
    OrderCancelRequested,
    OrderFilled,
    OrderId,
    Side,
)
from tengine.core.fixed import Quantity
from tengine.risk.monitor import assess
from tengine.risk.policy import MarginState
from tengine.risk.snapshot import PositionExposure
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner, RunnerStopped, SubmissionRefused

__all__ = ["MarginWatch"]

logger = logging.getLogger("tengine.stop_out")


class MarginWatch:
    """Close every position when equity reaches the configured maintenance cushion."""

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
        """Value accounts at fresh executable marks and enforce the configured stop-out floor."""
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
            assessment = assess(snapshot, self._gate.policy)
            if assessment.state is MarginState.LIQUIDATING:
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

            def still_matches(
                target_exposure: PositionExposure = exposure,
                target_quote: MarketQuote = quote,
                owner_account_id: AccountId = account_id,
            ) -> str | None:
                # The snapshot above was read outside the writer. A quote or another
                # close may be queued before this command, so re-check both identities
                # inside the single-writer boundary before making the forced fill durable.
                latest_quote = self._gate.engine.last_quote(target_exposure.instrument_id)
                if latest_quote is None or latest_quote.ts_ns != target_quote.ts_ns:
                    return "executable quote changed before forced close"
                current = self._gate.snapshot(
                    owner_account_id, self._clock.now_ns(), include_stale_marks=True
                )
                current_exposure = next(
                    (
                        item
                        for item in current.positions
                        if item.position_id == target_exposure.position_id
                    ),
                    None,
                )
                if current_exposure is None:
                    return "position is already closed"
                if current_exposure.instrument_id != target_exposure.instrument_id:
                    return "position instrument changed before forced close"
                if current_exposure.quantity != target_exposure.quantity:
                    return "position quantity changed before forced close"
                if self._gate.snapshot(owner_account_id, self._clock.now_ns()).has_stale_marks:
                    return "position quote became stale before forced close"
                return None

            try:
                outcomes = await self._runner.submit_checked(close, still_matches)
            except SubmissionRefused as exc:
                logger.info(
                    "deferred stop-out close for %s position %s: %s",
                    account_id,
                    exposure.position_id,
                    exc.reason,
                )
                continue

            produced.extend(outcomes)
            current_position = self._gate.books.position_by_id(exposure.position_id)
            is_flat = current_position is None or current_position.is_flat
            if any(isinstance(event, OrderFilled) for event in outcomes) and is_flat:
                self.liquidations += 1
            elif not is_flat:
                logger.error(
                    "incomplete stop-out for %s position %s; it remains open and will be retried",
                    account_id,
                    exposure.position_id,
                )

        remaining = self._gate.snapshot(account_id, self._clock.now_ns(), include_stale_marks=True)
        if remaining.positions:
            logger.error(
                "stop-out remains incomplete for %s: %d position(s) still open; next sweep will retry",
                account_id,
                len(remaining.positions),
            )
        return produced
