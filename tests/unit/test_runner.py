"""The engine boundary task: ordering, isolation of failures, and shutdown."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import pytest_asyncio

from tengine.core.bus import InProcessBus
from tengine.core.events import (
    AccountValuationUpdated,
    Event,
    HedgeModeActivated,
    InstrumentId,
    MarketQuote,
    OrderAccepted,
    OrderCanceled,
    OrderExpired,
    OrderExpirySweep,
    OrderFilled,
    OrderId,
    OrderRejected,
    OrderRiskRejected,
    OrderSubmitted,
    OrderTriggered,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.runtime.recovery import recover
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner, RunnerStopped, SubmissionRefused
from tests.support import ALICE, deposit, quote, submit


@pytest_asyncio.fixture
async def runner(tmp_path: Path):
    journal = EventJournal(tmp_path / "journal.jsonl")
    engine = EngineRunner(
        engine=EngineState(),
        books=Bookkeeper(),
        journal=journal,
        bus=InProcessBus(),
        session_factory=None,  # no read model: this suite is about the boundary itself
    )
    await engine.start()
    yield engine
    await engine.stop()
    journal.close()


class TestProcessing:
    async def test_a_submission_returns_what_it_caused(self, runner: EngineRunner) -> None:
        produced = await runner.submit(submit(1, "o1", OrderType.MARKET))
        assert [type(event).__name__ for event in produced] == ["OrderAccepted"]

    async def test_the_input_and_output_are_both_journalled(self, runner: EngineRunner) -> None:
        """Durability before anything else: the journal is the only durable record."""
        await runner.submit(submit(1, "o1", OrderType.MARKET))
        assert runner.journal.last_seq == 2, "the submission and its acceptance"

    async def test_the_journal_is_written_before_the_result_is_returned(
        self, runner: EngineRunner
    ) -> None:
        before = runner.journal.last_seq
        await runner.submit(submit(1, "o1", OrderType.MARKET))
        assert runner.journal.last_seq > before

    async def test_the_books_are_updated(self, runner: EngineRunner) -> None:
        await runner.submit(deposit("10000"))
        assert str(runner.books.cash(ALICE)) == "10000"

    async def test_events_are_published_to_the_bus(self, runner: EngineRunner) -> None:
        seen: list[Event] = []

        async def collect(event: Event) -> None:
            seen.append(event)

        runner.bus.subscribe(collect)
        await runner.submit(submit(1, "o1", OrderType.MARKET))
        assert [type(event).__name__ for event in seen] == ["OrderAccepted"]

    async def test_market_data_is_republished(self, runner: EngineRunner) -> None:
        """Inputs are not normally forwarded, but a quote is public and is the thing
        subscribers most want: a stream of fills with no quotes shows effects with no
        visible cause."""
        seen: list[Event] = []

        async def collect(event: Event) -> None:
            seen.append(event)

        runner.bus.subscribe(collect)
        await runner.submit(quote(1, "99", "101"))
        assert [type(event).__name__ for event in seen] == ["MarketQuote"]

    async def test_a_submission_is_never_forwarded_to_subscribers(
        self, runner: EngineRunner
    ) -> None:
        """Broadcasting one account's intent to every listener would leak it before the
        socket's tenancy filter had an account id to check."""
        seen: list[Event] = []

        async def collect(event: Event) -> None:
            seen.append(event)

        runner.bus.subscribe(collect)
        await runner.submit(submit(1, "o1", OrderType.MARKET))
        assert not any(type(event).__name__ == "OrderSubmitted" for event in seen)

    async def test_processed_counts_up(self, runner: EngineRunner) -> None:
        await runner.submit(submit(1, "o1", OrderType.MARKET))
        await runner.submit(quote(2, "99", "101"))
        assert runner.processed == 2

    async def test_expired_day_order_is_removed_before_a_late_market_quote(
        self, runner: EngineRunner
    ) -> None:
        day_ns = 86_400_000_000_000
        await runner.submit(
            submit(
                1,
                "day-order",
                OrderType.LIMIT,
                side=Side.BUY,
                quantity=1,
                limit="100",
                tif=TimeInForce.DAY,
            )
        )

        produced = await runner.submit(quote(day_ns, "99", "100"))
        expired = next(event for event in produced if isinstance(event, OrderExpired))
        assert expired.ts_ns == day_ns
        assert not any(isinstance(event, OrderFilled) for event in produced)
        assert runner.engine.order(OrderId("day-order")) is None

        journal_events = [record.event for record in runner.journal.replay()]
        sweep_index = next(
            index
            for index, event in enumerate(journal_events)
            if isinstance(event, OrderExpirySweep)
        )
        quote_index = next(
            index for index, event in enumerate(journal_events) if isinstance(event, MarketQuote)
        )
        assert sweep_index < quote_index

    async def test_opening_stop_order_is_not_rejected_for_buying_power(
        self, runner: EngineRunner
    ) -> None:
        await runner.submit(submit(1, "risk-stop", OrderType.STOP, side=Side.BUY, stop="101"))
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)

        produced = await runner.submit(quote(2, "100", "101"))

        assert any(isinstance(event, OrderFilled) for event in produced)
        assert not any(isinstance(event, OrderRejected) for event in produced)
        assert runner.engine.order(OrderId("risk-stop")) is None

        journal_events = [record.event for record in runner.journal.replay()]
        assert not any(isinstance(event, OrderTriggerRejectRequested) for event in journal_events)

    async def test_sl_trigger_cancels_tp_sibling_and_keeps_partial_stop_active(
        self, runner: EngineRunner
    ) -> None:
        await runner.submit(HedgeModeActivated(ts_ns=0))
        await runner.submit(deposit("100000"))
        await runner.submit(submit(1, "open-leg", OrderType.MARKET, side=Side.BUY, quantity=10))
        await runner.submit(quote(2, "99", "100"))

        position_id = PositionId("open-leg")
        group_id = "protective-group"
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        runner.risk.register_account(ALICE, is_margin=True)

        stop_id = OrderId("protective-sl")
        take_profit_id = OrderId("protective-tp")
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=stop_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.STOP,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                stop_price=Price.parse("90"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=take_profit_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.LIMIT,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                limit_price=Price.parse("110"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )

        produced = await runner.submit(quote(4, "89", "90", bid_size=5))
        trigger = next(event for event in produced if isinstance(event, OrderTriggered))
        fill = next(event for event in produced if isinstance(event, OrderFilled))
        assert trigger.order_id == stop_id
        assert fill.position_id == position_id
        assert str(fill.quantity) == "5"
        assert fill.price <= Price.parse("90")
        assert runner.engine.order(stop_id) is not None
        assert runner.engine.order(stop_id).leaves_quantity == Quantity.parse("5")
        assert runner.engine.order(take_profit_id) is None
        assert str(runner.books.position_by_id(position_id).quantity) == "5"

    async def test_protection_group_ids_are_scoped_to_their_position(
        self, runner: EngineRunner
    ) -> None:
        """A group id reused by a second position must not retire the first one's legs."""
        await runner.submit(HedgeModeActivated(ts_ns=0))
        await runner.submit(deposit("100000"))
        await runner.submit(
            submit(1, "first-position", OrderType.MARKET, side=Side.BUY, quantity=10)
        )
        await runner.submit(
            submit(2, "second-position", OrderType.MARKET, side=Side.BUY, quantity=10)
        )
        await runner.submit(quote(3, "99", "100"))

        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        runner.risk.register_account(ALICE, is_margin=True)
        shared_group_id = "reused-group-id"

        for position_order_id, stop_id, take_profit_id, stop_price, take_profit_price in (
            ("first-position", "first-sl", "first-tp", "90", "110"),
            ("second-position", "second-sl", "second-tp", "80", "120"),
        ):
            position_id = PositionId(position_order_id)
            await runner.submit(
                OrderSubmitted(
                    ts_ns=4,
                    account_id=ALICE,
                    order_id=OrderId(stop_id),
                    instrument_id=InstrumentId("AAPL"),
                    side=Side.SELL,
                    order_type=OrderType.STOP,
                    quantity=Quantity.parse("10"),
                    time_in_force=TimeInForce.GTC,
                    stop_price=Price.parse(stop_price),
                    position_id=position_id,
                    protection_group_id=shared_group_id,
                )
            )
            await runner.submit(
                OrderSubmitted(
                    ts_ns=4,
                    account_id=ALICE,
                    order_id=OrderId(take_profit_id),
                    instrument_id=InstrumentId("AAPL"),
                    side=Side.SELL,
                    order_type=OrderType.LIMIT,
                    quantity=Quantity.parse("10"),
                    time_in_force=TimeInForce.GTC,
                    limit_price=Price.parse(take_profit_price),
                    position_id=position_id,
                    protection_group_id=shared_group_id,
                )
            )

        # Only the first position's stop is reached: 90 at the Bid.
        await runner.submit(quote(5, "89", "90"))

        assert runner.engine.order(OrderId("first-sl")) is None
        assert runner.engine.order(OrderId("first-tp")) is None
        assert runner.engine.order(OrderId("second-sl")) is not None
        assert runner.engine.order(OrderId("second-tp")) is not None

    async def test_manual_market_close_preserves_protection_until_fill_and_sl_wins_race(
        self, runner: EngineRunner
    ) -> None:
        await runner.submit(HedgeModeActivated(ts_ns=0))
        await runner.submit(deposit("100000"))
        await runner.submit(
            submit(1, "manual-close-open", OrderType.MARKET, side=Side.BUY, quantity=10)
        )
        await runner.submit(quote(2, "99", "100"))

        position_id = PositionId("manual-close-open")
        group_id = "manual-close-protection"
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        runner.risk.register_account(ALICE, is_margin=True)
        stop_id = OrderId("manual-close-sl")
        take_profit_id = OrderId("manual-close-tp")
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=stop_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.STOP,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                stop_price=Price.parse("90"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=take_profit_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.LIMIT,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                limit_price=Price.parse("110"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )

        rejected_close = await runner.submit(
            OrderSubmitted(
                ts_ns=4,
                account_id=ALICE,
                order_id=OrderId("oversized-manual-close"),
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=Quantity.parse("11"),
                time_in_force=TimeInForce.DAY,
                position_id=position_id,
            )
        )
        assert any(isinstance(event, OrderRiskRejected) for event in rejected_close)
        assert runner.engine.order(stop_id) is not None
        assert runner.engine.order(take_profit_id) is not None
        assert runner.engine.order(OrderId("oversized-manual-close")) is None

        close_id = OrderId("manual-close-request")
        produced = await runner.submit(
            OrderSubmitted(
                ts_ns=4,
                account_id=ALICE,
                order_id=close_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.DAY,
                position_id=position_id,
            )
        )

        # Acceptance is not execution: both protective legs stay live while waiting
        # for an executable quote, and the close is journalled in the same OCO group.
        assert not any(isinstance(event, OrderCanceled) for event in produced)
        assert runner.engine.order(stop_id) is not None
        assert runner.engine.order(take_profit_id) is not None
        close_order = runner.engine.order(close_id)
        assert close_order is not None
        assert close_order.protection_group_id == group_id

        # A shallow quote partially fills the manual close. The remaining position
        # and both protective leaves must be reconciled before the next quote.
        partial = await runner.submit(quote(5, "99", "100", bid_size=5))
        close_fill = next(
            event
            for event in partial
            if isinstance(event, OrderFilled) and event.order_id == close_id
        )
        assert close_fill.quantity == Quantity.parse("5")
        close_order = runner.engine.order(close_id)
        stop_order = runner.engine.order(stop_id)
        take_profit_order = runner.engine.order(take_profit_id)
        assert close_order is not None and close_order.leaves_quantity == Quantity.parse("5")
        assert stop_order is not None and stop_order.leaves_quantity == Quantity.parse("5")
        assert take_profit_order is not None
        assert take_profit_order.leaves_quantity == Quantity.parse("5")
        assert runner.books.position_by_id(position_id).quantity == Quantity.parse("5")

        # If SL crosses while the close remainder is still working, the older
        # protective stop wins the shared group and retires the manual close.
        stopped = await runner.submit(quote(6, "89", "90", bid_size=5))
        assert any(
            isinstance(event, OrderFilled) and event.order_id == stop_id for event in stopped
        )
        assert not any(
            isinstance(event, OrderFilled) and event.order_id == close_id for event in stopped
        )
        assert runner.engine.order(close_id) is None
        assert runner.engine.order(stop_id) is None
        assert runner.engine.order(take_profit_id) is None
        assert runner.books.position_by_id(position_id).is_flat

    async def test_manual_market_close_and_marketable_tp_share_quote_capacity(
        self, runner: EngineRunner
    ) -> None:
        await runner.submit(HedgeModeActivated(ts_ns=0))
        await runner.submit(deposit("100000"))
        await runner.submit(submit(1, "tp-race-open", OrderType.MARKET, side=Side.BUY, quantity=10))
        await runner.submit(quote(2, "99", "100"))

        position_id = PositionId("tp-race-open")
        group_id = "tp-race-protection"
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        runner.risk.register_account(ALICE, is_margin=True)
        stop_id = OrderId("tp-race-sl")
        take_profit_id = OrderId("tp-race-tp")
        for order_id, order_type, price in (
            (stop_id, OrderType.STOP, "90"),
            (take_profit_id, OrderType.LIMIT, "110"),
        ):
            await runner.submit(
                OrderSubmitted(
                    ts_ns=3,
                    account_id=ALICE,
                    order_id=order_id,
                    instrument_id=InstrumentId("AAPL"),
                    side=Side.SELL,
                    order_type=order_type,
                    quantity=Quantity.parse("10"),
                    time_in_force=TimeInForce.GTC,
                    stop_price=Price.parse(price) if order_type is OrderType.STOP else None,
                    limit_price=Price.parse(price) if order_type is OrderType.LIMIT else None,
                    position_id=position_id,
                    protection_group_id=group_id,
                )
            )

        close_id = OrderId("tp-race-close")
        await runner.submit(
            OrderSubmitted(
                ts_ns=4,
                account_id=ALICE,
                order_id=close_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.DAY,
                position_id=position_id,
            )
        )

        first = await runner.submit(quote(5, "111", "112", bid_size=5))
        assert any(isinstance(event, OrderFilled) and event.order_id == close_id for event in first)
        assert not any(
            isinstance(event, OrderFilled) and event.order_id == take_profit_id for event in first
        )
        stop_order = runner.engine.order(stop_id)
        take_profit_order = runner.engine.order(take_profit_id)
        assert stop_order is not None and stop_order.leaves_quantity == Quantity.parse("5")
        assert take_profit_order is not None
        assert take_profit_order.leaves_quantity == Quantity.parse("5")

        second = await runner.submit(quote(6, "112", "113", bid_size=5))
        assert any(
            isinstance(event, OrderFilled) and event.order_id == close_id for event in second
        )
        assert runner.books.position_by_id(position_id).is_flat
        assert runner.engine.order(stop_id) is None
        assert runner.engine.order(take_profit_id) is None

    async def test_partial_tp_fill_resizes_sl_and_later_closes_remaining_position(
        self, runner: EngineRunner
    ) -> None:
        await runner.submit(HedgeModeActivated(ts_ns=0))
        await runner.submit(deposit("100000"))
        await runner.submit(submit(1, "tp-open-leg", OrderType.MARKET, side=Side.BUY, quantity=10))
        await runner.submit(quote(2, "99", "100"))

        position_id = PositionId("tp-open-leg")
        group_id = "tp-protection-group"
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        runner.risk.register_account(ALICE, is_margin=True)
        stop_id = OrderId("tp-protection-sl")
        take_profit_id = OrderId("tp-protection-tp")
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=stop_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.STOP,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                stop_price=Price.parse("90"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )
        await runner.submit(
            OrderSubmitted(
                ts_ns=3,
                account_id=ALICE,
                order_id=take_profit_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.LIMIT,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.GTC,
                limit_price=Price.parse("110"),
                position_id=position_id,
                protection_group_id=group_id,
            )
        )

        produced = await runner.submit(quote(4, "110", "111", bid_size=5))
        assert any(isinstance(event, OrderFilled) for event in produced)
        assert runner.books.position_by_id(position_id).quantity == Quantity.parse("5")
        resized_stop = runner.engine.order(stop_id)
        assert resized_stop is not None
        assert resized_stop.leaves_quantity == Quantity.parse("5")

        await runner.submit(quote(5, "89", "90", bid_size=5))
        assert runner.books.position_by_id(position_id).is_flat
        assert runner.engine.order(stop_id) is None
        assert runner.engine.order(take_profit_id) is None

    async def test_quote_publishes_private_valuation_for_accounts_holding_symbol(
        self, runner: EngineRunner
    ) -> None:
        runner.risk = RiskGate(engine=runner.engine, books=runner.books)
        await runner.submit(deposit("10000"))
        await runner.submit(submit(1, "o1", OrderType.MARKET, quantity=1))
        await runner.submit(quote(2, "99", "101"))
        seen: list[Event] = []

        async def collect(event: Event) -> None:
            seen.append(event)

        runner.bus.subscribe(collect)
        journal_before = runner.journal.last_seq
        await runner.submit(quote(3, "100", "102"))

        updates = [event for event in seen if isinstance(event, AccountValuationUpdated)]
        assert len(updates) == 1
        assert updates[0].account_id == ALICE
        assert updates[0].equity == runner.risk.snapshot(ALICE, 3).equity
        assert runner.journal.last_seq == journal_before + 1, (
            "derived valuation pushes must not be journalled"
        )


class TestOrdering:
    async def test_concurrent_submissions_are_serialised(self, runner: EngineRunner) -> None:
        """The property the whole design rests on: whatever the arrival order, exactly
        one task applies them, so there is no interleaving to reason about."""
        orders = [submit(index, f"o{index}", OrderType.MARKET) for index in range(20)]
        results = await asyncio.gather(*(runner.submit(order) for order in orders))

        accepted = [
            event.order_id
            for produced in results
            for event in produced
            if isinstance(event, OrderAccepted)
        ]
        assert len(accepted) == 20
        assert len(set(accepted)) == 20, "no order was processed twice"

    async def test_the_journal_sequence_has_no_gaps(self, runner: EngineRunner) -> None:
        await asyncio.gather(
            *(runner.submit(submit(i, f"o{i}", OrderType.MARKET)) for i in range(10))
        )
        sequences = [record.seq for record in runner.journal.replay()]
        assert sequences == list(range(1, len(sequences) + 1))

    async def test_a_fill_follows_the_order_that_caused_it(self, runner: EngineRunner) -> None:
        await runner.submit(submit(1, "o1", OrderType.MARKET, quantity=10))
        produced = await runner.submit(quote(2, "99", "101"))
        assert any(isinstance(event, OrderFilled) for event in produced)


class ExplodingEngine(EngineState):
    """Fails on quotes, works on everything else.

    A subclass rather than a monkeypatch because ``EngineState`` uses ``__slots__``, so
    ``apply`` genuinely cannot be reassigned -- the engine's immutability holding up
    even under a test trying to subvert it.
    """

    __slots__ = ()

    def apply(self, event: Event) -> list[Event]:
        if isinstance(event, MarketQuote):
            raise RuntimeError("simulated engine failure")
        return super().apply(event)


class TestFailureIsolation:
    async def test_a_pre_journal_failure_does_not_kill_the_writer(
        self, runner: EngineRunner
    ) -> None:
        """A rejected precondition has not changed durable state, so the writer can continue."""

        def fail_precondition() -> str:
            raise RuntimeError("simulated preflight failure")

        with pytest.raises(RuntimeError, match="simulated preflight failure"):
            await runner.submit_checked(submit(1, "refused", OrderType.MARKET), fail_precondition)

        produced = await runner.submit(submit(2, "o1", OrderType.MARKET))
        assert [type(event).__name__ for event in produced] == ["OrderAccepted"]

    async def test_the_failing_caller_sees_a_pre_journal_error(self, runner: EngineRunner) -> None:
        def fail_precondition() -> str:
            raise RuntimeError("simulated preflight failure")

        with pytest.raises(RuntimeError, match="simulated preflight failure"):
            await runner.submit_checked(submit(1, "refused", OrderType.MARKET), fail_precondition)

    async def test_a_failure_after_journalling_stops_the_writer(self, runner: EngineRunner) -> None:
        """Never keep trading after durable history moved but live state did not."""

        runner.engine = ExplodingEngine()
        before = runner.journal.last_seq
        with pytest.raises(RuntimeError, match="simulated engine failure"):
            await runner.submit(quote(1, "99", "101"))

        assert runner.journal.last_seq == before + 1
        assert not runner.running
        with pytest.raises(RunnerStopped, match="not running"):
            await runner.submit(submit(2, "o1", OrderType.MARKET))

    async def test_the_writer_keeps_counting_after_a_pre_journal_failure(
        self, runner: EngineRunner
    ) -> None:
        def fail_precondition() -> str:
            raise RuntimeError("simulated preflight failure")

        with pytest.raises(RuntimeError):
            await runner.submit_checked(submit(1, "refused", OrderType.MARKET), fail_precondition)
        await runner.submit(submit(2, "o1", OrderType.MARKET))
        assert runner.processed == 1, "the failed event was not counted as processed"


class TestLifecycle:
    async def test_submitting_before_start_is_refused(self, tmp_path: Path) -> None:
        journal = EventJournal(tmp_path / "j.jsonl")
        runner = EngineRunner(
            engine=EngineState(),
            books=Bookkeeper(),
            journal=journal,
            bus=InProcessBus(),
        )
        with pytest.raises(RunnerStopped):
            await runner.submit(submit(1, "o1", OrderType.MARKET))
        journal.close()

    async def test_submitting_after_stop_is_refused(self, runner: EngineRunner) -> None:
        await runner.stop()
        with pytest.raises(RunnerStopped):
            await runner.submit(submit(1, "o1", OrderType.MARKET))

    async def test_it_works_as_a_context_manager(self, tmp_path: Path) -> None:
        journal = EventJournal(tmp_path / "j.jsonl")
        async with EngineRunner(
            engine=EngineState(),
            books=Bookkeeper(),
            journal=journal,
            bus=InProcessBus(),
        ) as runner:
            assert await runner.submit(submit(1, "o1", OrderType.MARKET))
        journal.close()


class TestRecovery:
    async def test_a_restart_rebuilds_engine_and_books(self, tmp_path: Path) -> None:
        """The event-sourcing claim, exercised through the runner rather than in the
        abstract: run a session, throw the process away, replay, compare."""
        path = tmp_path / "journal.jsonl"

        journal = EventJournal(path)
        live = EngineRunner(
            engine=EngineState(),
            books=Bookkeeper(),
            journal=journal,
            bus=InProcessBus(),
        )
        await live.start()
        await live.submit(deposit("100000"))
        await live.submit(submit(1, "o1", OrderType.MARKET, quantity=100))
        await live.submit(quote(2, "149.98", "150.02", bid_size=500, ask_size=500))
        await live.submit(submit(3, "o2", OrderType.LIMIT, limit="1.00", quantity=10))
        await live.stop()
        journal.close()

        engine = EngineState()
        books = Bookkeeper()
        reopened = EventJournal(path)
        report = recover(engine=engine, books=books, journal=reopened)
        reopened.close()

        assert report.events_replayed > 0
        assert engine.to_snapshot() == live.engine.to_snapshot()
        assert books.ledger.balances(ALICE) == live.books.ledger.balances(ALICE)
        assert report.working_orders == 1, "the resting limit order survived the restart"

    async def test_recovery_preserves_protection_group_after_partial_manual_close(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "protected-close-journal.jsonl"
        journal = EventJournal(path)
        live = EngineRunner(
            engine=EngineState(),
            books=Bookkeeper(),
            journal=journal,
            bus=InProcessBus(),
        )
        await live.start()
        await live.submit(HedgeModeActivated(ts_ns=0))
        await live.submit(deposit("100000"))
        await live.submit(submit(1, "replay-protected-open", OrderType.MARKET, side=Side.BUY))
        await live.submit(quote(2, "99", "100"))

        position_id = PositionId("replay-protected-open")
        group_id = "replay-protection-group"
        for order_id, order_type, price in (
            ("replay-sl", OrderType.STOP, "90"),
            ("replay-tp", OrderType.LIMIT, "110"),
        ):
            await live.submit(
                OrderSubmitted(
                    ts_ns=3,
                    account_id=ALICE,
                    order_id=OrderId(order_id),
                    instrument_id=InstrumentId("AAPL"),
                    side=Side.SELL,
                    order_type=order_type,
                    quantity=Quantity.parse("10"),
                    time_in_force=TimeInForce.GTC,
                    stop_price=Price.parse(price) if order_type is OrderType.STOP else None,
                    limit_price=Price.parse(price) if order_type is OrderType.LIMIT else None,
                    position_id=position_id,
                    protection_group_id=group_id,
                )
            )
        close_id = OrderId("replay-manual-close")
        await live.submit(
            OrderSubmitted(
                ts_ns=4,
                account_id=ALICE,
                order_id=close_id,
                instrument_id=InstrumentId("AAPL"),
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=Quantity.parse("10"),
                time_in_force=TimeInForce.DAY,
                position_id=position_id,
            )
        )
        await live.submit(quote(5, "99", "100", bid_size=5))
        await live.stop()
        journal.close()

        recovered_engine = EngineState()
        recovered_books = Bookkeeper()
        with EventJournal(path) as reopened:
            report = recover(engine=recovered_engine, books=recovered_books, journal=reopened)

        assert report.working_orders == 3
        recovered_close = recovered_engine.order(close_id)
        recovered_stop = recovered_engine.order(OrderId("replay-sl"))
        recovered_tp = recovered_engine.order(OrderId("replay-tp"))
        assert recovered_close is not None
        assert recovered_close.protection_group_id == group_id
        assert recovered_close.leaves_quantity == Quantity.parse("5")
        assert recovered_stop is not None and recovered_stop.leaves_quantity == Quantity.parse("5")
        assert recovered_tp is not None and recovered_tp.leaves_quantity == Quantity.parse("5")
        assert recovered_books.position_by_id(position_id).quantity == Quantity.parse("5")

    async def test_recovery_rebuilds_accounting_if_a_crash_happened_before_fill_output_was_journalled(
        self, tmp_path: Path
    ) -> None:
        """The source quote is durable even if the process dies before appending its fill."""
        path = tmp_path / "interrupted-journal.jsonl"
        with EventJournal(path) as journal:
            journal.append(deposit("100000"))
            journal.append(submit(1, "interrupted-fill", OrderType.MARKET, quantity=100))
            # The runner would append OrderFilled after applying this quote. Deliberately
            # stop at the input boundary to model a process crash in that exact window.
            journal.append(quote(2, "149.98", "150.02", bid_size=500, ask_size=500))

        engine = EngineState()
        books = Bookkeeper()
        with EventJournal(path) as journal:
            report = recover(engine=engine, books=books, journal=journal)

        position = books.portfolio.positions(ALICE)
        assert len(position) == 1
        assert position[0].quantity == Quantity.from_int(100)
        assert books.cash(ALICE) == Money.parse("80987.9988")
        assert report.working_orders == 0


class TestPreconditions:
    """A checked submission decides against state the writer has already applied.

    This is the property the close endpoint relies on: the check and the action happen
    in one task, with nothing able to slip between them. Testing it here keeps the
    guarantee independent of the HTTP layer that happens to use it today.
    """

    async def test_a_refusal_journals_nothing(self, runner: EngineRunner) -> None:
        before = runner.journal.last_seq
        with pytest.raises(SubmissionRefused) as caught:
            await runner.submit_checked(submit(1, "o1", OrderType.MARKET), lambda: "not today")

        assert caught.value.reason == "not today"
        assert runner.journal.last_seq == before, "a refused submission is not durable"
        assert runner.engine.order(OrderId("o1")) is None
        assert runner.processed == 0

    async def test_the_check_sees_an_earlier_queued_submission(self, runner: EngineRunner) -> None:
        seen: dict[str, int] = {}

        def precondition() -> str | None:
            seen["working"] = len(runner.engine.working_orders())
            return None

        await asyncio.gather(
            runner.submit(submit(1, "o1", OrderType.LIMIT, limit="99")),
            runner.submit_checked(submit(2, "o2", OrderType.LIMIT, limit="99"), precondition),
        )

        assert seen["working"] == 1, "the second decision saw the first order resting"

    async def test_a_refusal_does_not_stop_the_writer(self, runner: EngineRunner) -> None:
        with pytest.raises(SubmissionRefused):
            await runner.submit_checked(submit(1, "o1", OrderType.MARKET), lambda: "no")

        produced = await runner.submit(submit(2, "o2", OrderType.MARKET))
        assert [type(event).__name__ for event in produced] == ["OrderAccepted"]



class TestBurstAndCrashRecovery:
    async def test_a_concurrent_submission_burst_replays_to_the_same_working_set(
        self, runner: EngineRunner
    ) -> None:
        """A burst must be serialized without loss, duplication, or replay drift."""
        count = 256
        produced = await asyncio.gather(
            *(
                runner.submit(
                    submit(
                        index + 1,
                        f"burst-{index:04d}",
                        OrderType.LIMIT,
                        side=Side.BUY,
                        limit="1",
                    )
                )
                for index in range(count)
            )
        )

        assert len(produced) == count
        assert runner.processed == count
        assert runner.journal.last_seq == count * 2
        live_ids = {str(order.order_id) for order in runner.engine.working_orders()}
        assert len(live_ids) == count

        replay_engine = EngineState()
        replay_books = Bookkeeper()
        report = recover(engine=replay_engine, books=replay_books, journal=runner.journal)
        replay_ids = {str(order.order_id) for order in replay_engine.working_orders()}

        assert report.events_replayed == count * 2
        assert replay_ids == live_ids

    async def test_a_crash_after_durable_input_rebuilds_the_missing_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If the input is durable but output append fails, restart must derive the output."""
        path = tmp_path / "crash-journal.jsonl"
        journal = EventJournal(path)
        runner = EngineRunner(
            engine=EngineState(),
            books=Bookkeeper(),
            journal=journal,
            bus=InProcessBus(),
            session_factory=None,
        )
        await runner.start()

        def fail_output_append(self: EventJournal, events: list[Event]) -> list[object]:
            raise OSError("simulated crash while persisting derived output")

        monkeypatch.setattr(EventJournal, "append_all", fail_output_append)
        with pytest.raises(OSError, match="simulated crash"):
            await runner.submit(submit(1, "crash-after-input", OrderType.LIMIT, limit="1"))

        assert runner.running is False
        assert journal.last_seq == 1, "only the accepted input reached durable storage"
        await runner.stop()
        journal.close()
        monkeypatch.undo()

        recovered_journal = EventJournal(path)
        try:
            recovered_engine = EngineState()
            recovered_books = Bookkeeper()
            report = recover(
                engine=recovered_engine,
                books=recovered_books,
                journal=recovered_journal,
            )

            assert report.events_replayed == 1
            assert recovered_engine.knows_order(OrderId("crash-after-input"))
            assert len(recovered_engine.working_orders()) == 1
        finally:
            recovered_journal.close()
