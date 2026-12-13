"""The engine boundary: one asyncio task, one writer.

This is the seam the whole architecture is built around. Requests, market data, and
timers all arrive concurrently; they are funnelled into a single queue, and exactly one
task drains it and calls the synchronous engine. Nothing else may touch ``EngineState``.

The payoff is that every concurrency question in the system has the same answer. Two
orders racing? They are ordered by the queue. A fill and a cancel arriving together?
Whichever the queue yields first. No locks, no interleaving, no partially-applied
state -- because there is only one writer, which is the LMAX single-writer principle
and the reason the core could be written without a single ``await`` in it.

Why submissions return a result
-------------------------------
``submit`` awaits a future that the runner resolves once the event has been processed.
The alternative -- accept the order, return 202, make the client poll -- pushes the
queue's existence into the API contract for no benefit. The queue is an implementation
detail of how ordering is achieved, not something a caller should have to model.

Ordering of side effects
------------------------
Per event, strictly: journal the input, apply it, journal the output, update the books,
write the read model, then publish. The journal is written **first and separately**
because it is the only durable record. If the process dies after journalling and before
the database write, replay reconstructs everything; if it died the other way round,
there would be nothing to replay from.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tengine.core.bus import Bus
from tengine.core.events import (
    AccountValuationUpdated,
    AdminBalanceAdjusted,
    Event,
    ForcedPositionCloseRequested,
    FundsDeposited,
    FundsWithdrawn,
    IndexPriceUpdated,
    MarketQuote,
    MarketTrade,
    MarkPriceUpdated,
    OrderAmendRejected,
    OrderAmendRequested,
    OrderCancelRequested,
    OrderExpirySweep,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    OrderTriggered,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Quantity, Rounding, div_round
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.ledger.entries import Transaction
from tengine.persistence.projections import ProjectionBatch, ProjectionWriter
from tengine.persistence.session import session_scope
from tengine.risk.margin import initial_requirement, maintenance_requirement
from tengine.runtime.marks import marks_for
from tengine.runtime.risk_gate import RiskGate

__all__ = ["EngineRunner", "RunnerStopped", "SubmissionRefused"]

_NANOS_PER_UTC_DAY = 86_400_000_000_000


class RunnerStopped(RuntimeError):
    """Raised on a submission that the runner will never process."""


class SubmissionRefused(RuntimeError):
    """Raised when a submission's precondition fails inside the single writer.

    The check runs immediately before the event is journalled, in the same task that
    owns the state, so nothing can change between deciding and applying. A refusal
    therefore leaves no journal entry, no order, and no financial effect: the caller is
    told why and nothing half-applied exists to clean up.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _Submission:
    event: Event
    future: asyncio.Future[list[Event]]
    precondition: Callable[[], str | None] | None = None
    """Decided by the writer, not the caller. None means no extra check."""


class EngineRunner:
    """Owns ``EngineState`` and is the only thing permitted to call it."""

    __slots__ = (
        "_factory",
        "_queue",
        "_running",
        "_task",
        "books",
        "bus",
        "engine",
        "journal",
        "processed",
        "risk",
    )

    def __init__(
        self,
        *,
        engine: EngineState,
        books: Bookkeeper,
        journal: EventJournal,
        bus: Bus,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        risk: RiskGate | None = None,
        maxsize: int = 1024,
    ) -> None:
        self.risk = risk
        self.engine = engine
        self.books = books
        self.journal = journal
        self.bus = bus
        self._factory = session_factory
        self._queue: asyncio.Queue[_Submission] = asyncio.Queue(maxsize=maxsize)
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.processed = 0

    # ---- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        if self._task is not None:  # pragma: no cover - defensive
            raise RuntimeError("runner is already started")
        self._running = True
        self._task = asyncio.create_task(self._drain(), name="engine-boundary")

    async def stop(self) -> None:
        """Stop draining and fail anything still queued.

        Silently dropping queued submissions would leave their callers awaiting a future
        that can never resolve, which surfaces as a hung request rather than an error.
        """
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

        while not self._queue.empty():
            pending = self._queue.get_nowait()
            if not pending.future.done():
                pending.future.set_exception(RunnerStopped("engine stopped before processing"))
            self._queue.task_done()

    @property
    def running(self) -> bool:
        """Whether the writer task is alive and able to take submissions.

        Read by the readiness check. A process whose writer has died still answers HTTP
        requests and still serves its last projections, which is exactly the state that
        must not be reported as ready: every submission would queue forever.
        """
        task = self._task
        return self._running and task is not None and not task.done()

    async def __aenter__(self) -> EngineRunner:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # ---- submitting ---------------------------------------------------------

    async def submit(self, event: Event) -> list[Event]:
        """Queue an event and await everything it causes."""
        return await self._submit(event, None)

    async def submit_checked(
        self, event: Event, precondition: Callable[[], str | None]
    ) -> list[Event]:
        """Queue an event whose precondition is checked by the writer itself.

        This is the only place a *decision about current state* can be atomic with the
        action it authorises. A handler that reads positions and then submits has a
        window between the two, and two concurrent requests can both pass the same
        check; here the check runs inside the single-writer task, with every other
        submission queued behind it, so the second request sees the first one's order.

        ``precondition`` returns a refusal reason or None. A refusal raises
        ``SubmissionRefused`` and applies nothing.
        """
        return await self._submit(event, precondition)

    async def _submit(
        self, event: Event, precondition: Callable[[], str | None] | None
    ) -> list[Event]:
        if not self._running:
            raise RunnerStopped("engine is not running")

        future: asyncio.Future[list[Event]] = asyncio.get_running_loop().create_future()
        await self._queue.put(_Submission(event=event, future=future, precondition=precondition))
        return await future

    async def drain(self) -> None:
        """Wait until everything queued so far has been processed. For tests."""
        await self._queue.join()

    # ---- the single writer --------------------------------------------------

    async def _drain(self) -> None:
        while True:
            submission = await self._queue.get()
            seq_before = self.journal.last_seq
            durable_failure = False
            try:
                produced = await self._step(submission.event, submission.precondition)
            except asyncio.CancelledError:
                if not submission.future.done():
                    submission.future.set_exception(RunnerStopped("cancelled mid-step"))
                self._queue.task_done()
                raise
            except Exception as error:
                if not submission.future.done():
                    submission.future.set_exception(error)
                # Before the first journal append, a failed request has changed no
                # durable state and the writer can safely continue. After an append,
                # however, the in-memory engine/books may be only partly advanced or
                # the SQL projection may be behind. Continuing would accept trades
                # against a state that cannot be reconciled until replay.
                durable_failure = self.journal.failed or self.journal.last_seq > seq_before
                if durable_failure:
                    self._running = False
            else:
                if not submission.future.done():
                    submission.future.set_result(produced)
            finally:
                self._queue.task_done()

            if durable_failure:
                # Fail every request already queued behind the broken transition rather
                # than leaving callers waiting forever or processing against bad state.
                while not self._queue.empty():
                    pending = self._queue.get_nowait()
                    if not pending.future.done():
                        pending.future.set_exception(
                            RunnerStopped("engine stopped after a durable processing failure")
                        )
                    self._queue.task_done()
                return

    async def _step(
        self, event: Event, precondition: Callable[[], str | None] | None = None
    ) -> list[Event]:
        # 0a. The caller's precondition, decided now: the state it reads cannot move
        #     between this line and the journal write two lines later.
        if precondition is not None:
            precondition_failure = precondition()
            if precondition_failure is not None:
                raise SubmissionRefused(precondition_failure)

        # Forced stop-out commands must be an exact, position-bound reduction.
        # This is checked by the single writer for every caller, not only MarginWatch,
        # so a stale snapshot or malformed internal command can never reverse a hedge leg.
        if isinstance(event, ForcedPositionCloseRequested):
            position = self.books.position_by_id(event.position_id)
            if position is None or position.is_flat:
                raise SubmissionRefused("forced close target position is missing or already flat")
            if (
                position.account_id != event.account_id
                or position.instrument_id != event.instrument_id
            ):
                raise SubmissionRefused(
                    "forced close target does not belong to this account/instrument"
                )
            expected_side = Side.SELL if position.quantity.is_positive else Side.BUY
            expected_quantity = Quantity(abs(position.quantity.raw))
            if event.side is not expected_side or event.quantity != expected_quantity:
                raise SubmissionRefused("forced close must exactly offset the current position")

        # A manual market close and the active SL/TP pair are alternative exits
        # for the same position, not additive close reservations. Attach the close
        # order to that protection group so quote allocation and replay preserve the
        # relationship until an actual fill resolves it.
        if (
            isinstance(event, OrderSubmitted)
            and event.position_id is not None
            and event.order_type is OrderType.MARKET
            and event.protection_group_id is None
        ):
            protection_groups = {
                order.protection_group_id
                for order in self.engine.working_orders()
                if order.account_id == event.account_id
                and order.instrument_id == event.instrument_id
                and order.position_id == event.position_id
                and order.protection_group_id is not None
            }
            if len(protection_groups) > 1:
                raise SubmissionRefused(
                    "position has conflicting active protection groups; reconcile SL/TP first"
                )
            if protection_groups:
                event = replace(event, protection_group_id=next(iter(protection_groups)))

        preflight_produced: list[Event] = []
        preflight_source: Event | None = None

        if isinstance(event, AdminBalanceAdjusted):
            self.books.validate_admin_adjustment(event)
        if isinstance(event, FundsWithdrawn):
            self.books.validate_withdrawal(event)
            if self.risk is not None:
                snapshot = self.risk.snapshot(event.account_id, event.ts_ns)
                if snapshot.is_margin_account:
                    reserved = (
                        maintenance_requirement(snapshot, self.risk.policy).total
                        + snapshot.pending_margin
                    )
                    if snapshot.equity - event.amount < reserved:
                        raise ValueError(
                            "withdrawal would breach maintenance or pending margin reserves"
                        )
                elif snapshot.cash - event.amount < snapshot.pending_cash:
                    raise ValueError("withdrawal would consume cash reserved for pending orders")
        if isinstance(event, FundsDeposited):
            self.books.validate_deposit(event)

        # Enforce DAY expiry after request validation but before risk screening or
        # market execution. The sweep is journalled so restart reproduces the transition.
        if not isinstance(event, OrderExpirySweep):
            due = any(
                order.time_in_force is TimeInForce.DAY
                and event.ts_ns
                >= (order.accepted_at_ns // _NANOS_PER_UTC_DAY + 1) * _NANOS_PER_UTC_DAY
                for order in self.engine.working_orders()
            )
            if due:
                sweep = OrderExpirySweep(ts_ns=event.ts_ns)
                preflight_source = sweep
                self.journal.append(sweep)
                expired = self.engine.apply(sweep)
                if expired:
                    self.journal.append_all(expired)
                    preflight_produced.extend(expired)

        if isinstance(event, OrderAmendRequested) and self.risk is not None:
            current = self.engine.order(event.order_id)
            if current is not None:
                refusal = self.risk.screen_amendment(event, current)
                if refusal is not None:
                    rejected = OrderAmendRejected(
                        ts_ns=event.ts_ns,
                        account_id=event.account_id,
                        order_id=event.order_id,
                        reason=refusal.reason,
                    )
                    self.journal.append(rejected)
                    if preflight_source is not None and preflight_produced:
                        await self._commit_preflight(preflight_source, preflight_produced)
                    await self.bus.publish(rejected)
                    self.processed += 1
                    return [*preflight_produced, rejected]

        # 0. Pre-trade risk, *before* anything is journalled. A refused order is
        #    recorded as a single self-contained OrderRiskRejected and the submission is
        #    never written, so a replayed journal cannot hand the engine an order that
        #    was refused in the live run. See runtime.risk_gate for why that matters.
        if isinstance(event, OrderSubmitted) and self.risk is not None:
            refusal = self.risk.screen(event)
            if refusal is not None:
                self.journal.append(refusal)
                if preflight_source is not None and preflight_produced:
                    await self._commit_preflight(preflight_source, preflight_produced)
                await self.bus.publish(refusal)
                self.processed += 1
                return [*preflight_produced, refusal]

        # A pending order is screened again immediately before the market event
        # can trigger or fill it. These rejection commands are journalled first so
        # replay removes the order before applying the same quote/print.
        if self.risk is not None and isinstance(event, MarketQuote | MarketTrade):
            for rejection in self.risk.screen_pending_triggers(event):
                self.journal.append(rejection)
                outcomes = self.engine.apply(rejection)
                if outcomes:
                    self.journal.append_all(outcomes)
                    preflight_produced.extend(outcomes)

        protection_metadata = {
            order.order_id: (order.position_id, order.protection_group_id)
            for order in self.engine.working_orders()
            if order.position_id is not None and order.protection_group_id is not None
        }

        # 1. Durability first. Everything after this is reconstructible from the journal.
        self.journal.append(event)

        # 2. The synchronous core. No await, no I/O, no clock read.
        produced = preflight_produced + self.engine.apply(event)
        if produced:
            self.journal.append_all(produced)

        # 3. The books, also synchronous. The source event is applied too, because
        #    deposits are inputs rather than engine output.
        transactions: list[Transaction] = self.books.apply(event)
        transactions.extend(self.books.apply_all(produced))

        # A partial close changes the remaining size of every protection on that
        # exact hedge leg. Reconcile the sibling before another market event can run.
        for followup in self._position_protection_followups(produced, protection_metadata):
            command: Event = followup
            if isinstance(command, OrderAmendRequested) and self.risk is not None:
                current = self.engine.order(command.order_id)
                if current is not None:
                    refusal = self.risk.screen_amendment(command, current)
                    if refusal is not None:
                        command = OrderCancelRequested(
                            ts_ns=command.ts_ns,
                            account_id=command.account_id,
                            order_id=command.order_id,
                        )
            self.journal.append(command)
            outcomes = self.engine.apply(command)
            if outcomes:
                self.journal.append_all(outcomes)
                produced.extend(outcomes)
                transactions.extend(self.books.apply_all(outcomes))

        # 4. The read model. A failure here is recoverable by replay; a failure before
        #    step 1 would not be, which is why the order is what it is.
        await self._project(event, produced, transactions)

        # 5. Fan out to WebSocket subscribers.
        #
        # Market data is republished even though it is an *input* rather than something
        # the engine produced: a quote is what subscribers most want, and it is public,
        # so a stream carrying only fills would show effects with no visible cause.
        # Other inputs are deliberately not forwarded -- broadcasting OrderSubmitted
        # would publish one account's intent to every listener before the tenancy
        # filter in the WebSocket handler had any account id to check it against.
        if isinstance(event, MarketQuote | MarketTrade | IndexPriceUpdated | MarkPriceUpdated):
            await self.bus.publish(event)
        for outcome in produced:
            await self.bus.publish(outcome)

        # Publish the live CFD account figures after the quote and its fills have
        # been applied. Last known quotes remain the valuation basis while a market is
        # closed; forced stop-out uses that same last executable side.
        if self.risk is not None:
            valuation_accounts = {
                outcome.account_id for outcome in produced if isinstance(outcome, OrderFilled)
            }
            if isinstance(event, MarketQuote):
                for account_id in self.books.account_ids():
                    if any(
                        position.position.instrument_id == event.instrument_id
                        for position in self.books.hedge_positions(account_id)
                    ):
                        valuation_accounts.add(account_id)

            for account_id in sorted(valuation_accounts):
                fresh_snapshot = self.risk.snapshot(account_id, event.ts_ns)
                snapshot = self.risk.snapshot(account_id, event.ts_ns, include_stale_marks=True)
                marks = marks_for(self.engine, self.books, account_id)
                used_margin = initial_requirement(snapshot.gross_exposure, self.risk.policy)
                margin_level_bps = (
                    None
                    if used_margin.is_zero
                    else div_round(
                        snapshot.equity.raw * 10_000,
                        used_margin.raw,
                        Rounding.DOWN,
                    )
                )
                await self.bus.publish(
                    AccountValuationUpdated(
                        ts_ns=event.ts_ns,
                        account_id=account_id,
                        balance=self.books.balance(account_id),
                        equity=snapshot.equity,
                        used_margin=used_margin,
                        free_margin=snapshot.equity - used_margin,
                        margin_level_bps=margin_level_bps,
                        stale_marks=fresh_snapshot.has_stale_marks,
                        unrealized_pnl=self.books.unrealized_pnl(account_id, marks),
                        realized_pnl=self.books.realized_pnl(account_id),
                        fees=self.books.fees_paid(account_id),
                    )
                )

        self.processed += 1
        return produced

    async def _commit_preflight(self, source: Event, produced: Sequence[Event]) -> None:
        """Project durable preflight transitions if the following command is refused."""
        transactions = self.books.apply_all(produced)
        await self._project(source, produced, transactions)
        for outcome in produced:
            await self.bus.publish(outcome)

    def _position_protection_followups(
        self,
        produced: Sequence[Event],
        protection_metadata: dict[OrderId, tuple[PositionId, str]],
    ) -> list[Event]:
        """Keep SL/TP siblings mutually safe and capped to the remaining hedge quantity."""
        # The group id is only unique inside one position: two positions may reuse it.
        # Keying by (position, group) keeps one position's trigger from retiring the
        # protection of another one that happens to carry the same label.
        triggered_groups: dict[tuple[PositionId, str], tuple[OrderId, int]] = {}
        for event in produced:
            if not isinstance(event, OrderTriggered):
                continue
            metadata = protection_metadata.get(event.order_id)
            if metadata is None:
                continue
            position_id, group_id = metadata
            triggered_groups[(position_id, group_id)] = (event.order_id, event.ts_ns)

        followups: list[Event] = []
        for (position_id, group_id), (triggered_order_id, ts_ns) in triggered_groups.items():
            for order in self.engine.working_orders():
                if (
                    order.position_id == position_id
                    and order.protection_group_id == group_id
                    and order.order_id != triggered_order_id
                ):
                    followups.append(
                        OrderCancelRequested(
                            ts_ns=ts_ns,
                            account_id=order.account_id,
                            order_id=order.order_id,
                        )
                    )

        affected_times = {
            event.position_id: event.ts_ns
            for event in produced
            if isinstance(event, OrderFilled) and event.position_id is not None
        }
        for (position_id, _), (_, ts_ns) in triggered_groups.items():
            affected_times[position_id] = ts_ns

        for position_id, ts_ns in affected_times.items():
            position = self.books.position_by_id(position_id)
            remaining = (
                abs(position.quantity) if position is not None and not position.is_flat else None
            )
            active = [
                order
                for order in self.engine.working_orders()
                if order.position_id == position_id and order.protection_group_id is not None
            ]
            for order in active:
                order_group_id = order.protection_group_id
                triggered = (
                    triggered_groups.get((position_id, order_group_id))
                    if order_group_id is not None
                    else None
                )
                if triggered is not None and order.order_id != triggered[0]:
                    continue
                if remaining is None:
                    followups.append(
                        OrderCancelRequested(
                            ts_ns=ts_ns,
                            account_id=order.account_id,
                            order_id=order.order_id,
                        )
                    )
                elif order.leaves_quantity > remaining:
                    followups.append(
                        OrderAmendRequested(
                            ts_ns=ts_ns,
                            account_id=order.account_id,
                            order_id=order.order_id,
                            expected_quantity=order.quantity,
                            expected_filled_quantity=order.filled_quantity,
                            expected_limit_price=order.limit_price,
                            expected_stop_price=order.stop_price,
                            expected_time_in_force=order.time_in_force,
                            quantity=order.filled_quantity + remaining,
                            limit_price=order.limit_price,
                            stop_price=order.stop_price,
                            time_in_force=order.time_in_force,
                        )
                    )
        return followups

    async def _project(
        self,
        source: Event,
        produced: Sequence[Event],
        transactions: Sequence[Transaction],
    ) -> None:
        if self._factory is None:
            return
        batch = ProjectionBatch(
            source=source, produced=tuple(produced), transactions=tuple(transactions)
        )
        async with session_scope(self._factory) as session:
            await ProjectionWriter(session).write(batch, self.books)
