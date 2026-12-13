"""The engine core: validation, lifecycle, and the sync/pure contract."""

from __future__ import annotations

from dataclasses import replace
from typing import ClassVar

import pytest

from tengine.core.events import (
    Event,
    MarketQuote,
    OrderAccepted,
    OrderAmended,
    OrderAmendRejected,
    OrderAmendRequested,
    OrderCanceled,
    OrderCancelRejected,
    OrderExpired,
    OrderExpirySweep,
    OrderFilled,
    OrderId,
    OrderRejected,
    OrderStatus,
    OrderTriggered,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import ZeroFees
from tengine.engine.fills import QuoteDrivenFillModel
from tengine.engine.slippage import NoSlippage
from tengine.engine.state import EngineState
from tests.support import AAPL, ALICE, BOB, MSFT, cancel, quote, submit, trade


@pytest.fixture
def engine() -> EngineState:
    return EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())


def kinds(events: list[Event]) -> list[str]:
    return [type(e).__name__ for e in events]


def only[E: Event](events: list[Event], kind: type[E]) -> E:
    matches = [e for e in events if isinstance(e, kind)]
    assert len(matches) == 1, f"expected exactly one {kind.__name__}, got {kinds(events)}"
    return matches[0]


class TestValidation:
    def test_a_valid_order_is_accepted(self, engine: EngineState) -> None:
        produced = engine.apply(submit(1, "o1", OrderType.MARKET))
        assert kinds(produced) == ["OrderAccepted"]

    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"order_type": OrderType.LIMIT}, "requires a limit price"),
            ({"order_type": OrderType.STOP}, "requires a stop price"),
            ({"order_type": OrderType.STOP_LIMIT, "stop": "98"}, "requires a limit price"),
            ({"order_type": OrderType.STOP_LIMIT, "limit": "98"}, "requires a stop price"),
            ({"order_type": OrderType.MARKET, "limit": "98"}, "must not carry a limit price"),
            ({"order_type": OrderType.MARKET, "stop": "98"}, "must not carry a stop price"),
            ({"order_type": OrderType.LIMIT, "limit": "98", "stop": "97"}, "must not carry a stop"),
            ({"order_type": OrderType.STOP, "stop": "98", "limit": "97"}, "must not carry a limit"),
            ({"order_type": OrderType.MARKET, "quantity": 0}, "must be positive"),
            ({"order_type": OrderType.MARKET, "quantity": -5}, "must be positive"),
            ({"order_type": OrderType.LIMIT, "limit": "0"}, "limit price must be positive"),
            ({"order_type": OrderType.STOP, "stop": "0"}, "stop price must be positive"),
        ],
    )
    def test_malformed_orders_are_rejected(
        self, engine: EngineState, kwargs: dict[str, object], reason: str
    ) -> None:
        produced = engine.apply(submit(1, "o1", **kwargs))  # type: ignore[arg-type]
        rejection = only(produced, OrderRejected)
        assert reason in rejection.reason
        assert engine.working_orders() == ()

    def test_duplicate_order_ids_are_refused(self, engine: EngineState) -> None:
        """A resubmitted id is a client retry bug far more often than a deliberate reuse."""
        engine.apply(submit(1, "o1", OrderType.MARKET))
        rejection = only(engine.apply(submit(2, "o1", OrderType.MARKET)), OrderRejected)
        assert "duplicate order id" in rejection.reason

    def test_ids_are_not_recycled_after_completion(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=10))
        engine.apply(quote(2, "99", "101"))
        assert engine.order(OrderId("o1")) is None, "the order should be complete"

        rejection = only(engine.apply(submit(3, "o1", OrderType.MARKET)), OrderRejected)
        assert "duplicate order id" in rejection.reason

    def test_rejections_carry_the_submission_timestamp(self, engine: EngineState) -> None:
        rejection = only(engine.apply(submit(42, "o1", OrderType.LIMIT)), OrderRejected)
        assert rejection.ts_ns == 42


class TestLifecycle:
    def test_submission_alone_never_fills(self, engine: EngineState) -> None:
        """Fills come from market events only. Filling against a remembered quote would
        hand out liquidity another order already consumed."""
        engine.apply(quote(1, "99", "101"))
        produced = engine.apply(submit(2, "o1", OrderType.MARKET))
        assert kinds(produced) == ["OrderAccepted"]

    def test_a_full_fill_completes_the_order(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=10))
        fill = only(engine.apply(quote(2, "99", "101")), OrderFilled)
        assert fill.price == Price.parse("101")
        assert fill.quantity == Quantity.from_int(10)
        assert fill.leaves_quantity.is_zero
        assert engine.order(OrderId("o1")) is None

    def test_partial_fills_leave_the_order_working(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=250))
        first = only(engine.apply(quote(2, "99", "101", ask_size=100)), OrderFilled)
        assert first.leaves_quantity == Quantity.from_int(150)

        working = engine.order(OrderId("o1"))
        assert working is not None
        assert working.status is OrderStatus.PARTIALLY_FILLED

    def test_fills_carry_the_market_events_timestamp(self, engine: EngineState) -> None:
        """No clock is read anywhere: causation is visible in the data."""
        engine.apply(submit(1, "o1", OrderType.MARKET))
        fill = only(engine.apply(quote(777, "99", "101")), OrderFilled)
        assert fill.ts_ns == 777

    def test_fill_ids_are_unique_and_deterministic(self, engine: EngineState) -> None:
        engine.apply(submit(1, "a", OrderType.MARKET, quantity=10))
        engine.apply(submit(2, "b", OrderType.MARKET, quantity=10))
        fills = [e for e in engine.apply(quote(3, "99", "101")) if isinstance(e, OrderFilled)]
        assert [str(f.fill_id) for f in fills] == ["fill-1", "fill-2"]

    def test_fees_are_zero_until_the_ledger_exists(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET))
        assert only(engine.apply(quote(2, "99", "101")), OrderFilled).fees == Money.zero()

    def test_a_stop_emits_a_trigger_before_its_fill(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.STOP, side=Side.SELL, stop="98"))
        produced = engine.apply(quote(2, "97", "97.10"))
        assert kinds(produced) == ["OrderTriggered", "OrderFilled"]
        assert only(produced, OrderTriggered).trigger_price == Price.parse("97")

    def test_instruments_are_isolated(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, instrument=AAPL))
        assert engine.apply(quote(2, "99", "101", instrument=MSFT)) == []
        assert engine.order(OrderId("o1")) is not None


class TestAmendments:
    @pytest.mark.parametrize(
        ("order_type", "old_limit", "old_stop", "new_limit", "new_stop"),
        [
            (OrderType.MARKET, None, None, None, None),
            (OrderType.LIMIT, "50", None, "51", None),
            (OrderType.STOP, None, "60", None, "61"),
            (OrderType.STOP_LIMIT, "50", "60", "51", "61"),
        ],
    )
    def test_all_order_types_can_be_amended(
        self,
        engine: EngineState,
        order_type: OrderType,
        old_limit: str | None,
        old_stop: str | None,
        new_limit: str | None,
        new_stop: str | None,
    ) -> None:
        engine.apply(
            submit(
                1,
                "amend-me",
                order_type,
                quantity=10,
                limit=old_limit,
                stop=old_stop,
            )
        )
        current = engine.order(OrderId("amend-me"))
        assert current is not None
        event = OrderAmendRequested(
            ts_ns=2,
            account_id=current.account_id,
            order_id=current.order_id,
            expected_quantity=current.quantity,
            expected_filled_quantity=current.filled_quantity,
            expected_limit_price=current.limit_price,
            expected_stop_price=current.stop_price,
            expected_time_in_force=current.time_in_force,
            quantity=Quantity.from_int(20),
            limit_price=None if new_limit is None else Price.parse(new_limit),
            stop_price=None if new_stop is None else Price.parse(new_stop),
            time_in_force=TimeInForce.GTC,
        )
        result = engine.apply(event)
        assert len(result) == 1 and isinstance(result[0], OrderAmended)
        amended = engine.order(OrderId("amend-me"))
        assert amended is not None
        assert amended.quantity == Quantity.from_int(20)
        assert amended.filled_quantity.is_zero
        assert amended.time_in_force is TimeInForce.GTC
        assert amended.limit_price == (None if new_limit is None else Price.parse(new_limit))
        assert amended.stop_price == (None if new_stop is None else Price.parse(new_stop))

    def test_price_change_and_size_increase_lose_time_priority(self, engine: EngineState) -> None:
        engine.apply(submit(1, "priority-amend", OrderType.LIMIT, limit="50"))
        current = engine.order(OrderId("priority-amend"))
        assert current is not None
        amended = engine.apply(
            OrderAmendRequested(
                ts_ns=2,
                account_id=current.account_id,
                order_id=current.order_id,
                expected_quantity=current.quantity,
                expected_filled_quantity=current.filled_quantity,
                expected_limit_price=current.limit_price,
                expected_stop_price=current.stop_price,
                expected_time_in_force=current.time_in_force,
                quantity=Quantity.from_int(20),
                limit_price=Price.parse("51"),
                stop_price=None,
                time_in_force=current.time_in_force,
            )
        )
        assert isinstance(amended[0], OrderAmended)
        updated = engine.order(OrderId("priority-amend"))
        assert updated is not None
        assert updated.arrival > current.arrival

    def test_quantity_reduction_keeps_time_priority(self, engine: EngineState) -> None:
        engine.apply(submit(1, "priority-reduce", OrderType.LIMIT, limit="50"))
        current = engine.order(OrderId("priority-reduce"))
        assert current is not None
        amended = engine.apply(
            OrderAmendRequested(
                ts_ns=2,
                account_id=current.account_id,
                order_id=current.order_id,
                expected_quantity=current.quantity,
                expected_filled_quantity=current.filled_quantity,
                expected_limit_price=current.limit_price,
                expected_stop_price=current.stop_price,
                expected_time_in_force=current.time_in_force,
                quantity=Quantity.from_int(5),
                limit_price=current.limit_price,
                stop_price=None,
                time_in_force=current.time_in_force,
            )
        )
        assert isinstance(amended[0], OrderAmended)
        updated = engine.order(OrderId("priority-reduce"))
        assert updated is not None
        assert updated.arrival == current.arrival

    def test_partial_fill_cannot_be_amended_below_filled_quantity(
        self, engine: EngineState
    ) -> None:
        engine.apply(submit(1, "partial-amend", OrderType.MARKET, quantity=200))
        engine.apply(quote(2, "99", "101", ask_size=100))
        current = engine.order(OrderId("partial-amend"))
        assert current is not None
        rejected = engine.apply(
            OrderAmendRequested(
                ts_ns=3,
                account_id=current.account_id,
                order_id=current.order_id,
                expected_quantity=current.quantity,
                expected_filled_quantity=current.filled_quantity,
                expected_limit_price=current.limit_price,
                expected_stop_price=current.stop_price,
                expected_time_in_force=current.time_in_force,
                quantity=Quantity.from_int(50),
                limit_price=None,
                stop_price=None,
                time_in_force=current.time_in_force,
            )
        )
        assert len(rejected) == 1
        rejection = rejected[0]
        assert isinstance(rejection, OrderAmendRejected)
        assert "below already-filled" in rejection.reason
        assert engine.order(OrderId("partial-amend")) == current

    def test_amending_total_to_filled_quantity_cancels_the_remainder(
        self, engine: EngineState
    ) -> None:
        engine.apply(submit(1, "reduce-to-filled", OrderType.MARKET, quantity=200))
        engine.apply(quote(2, "99", "101", ask_size=100))
        current = engine.order(OrderId("reduce-to-filled"))
        assert current is not None
        produced = engine.apply(
            OrderAmendRequested(
                ts_ns=3,
                account_id=current.account_id,
                order_id=current.order_id,
                expected_quantity=current.quantity,
                expected_filled_quantity=current.filled_quantity,
                expected_limit_price=current.limit_price,
                expected_stop_price=current.stop_price,
                expected_time_in_force=current.time_in_force,
                quantity=current.filled_quantity,
                limit_price=None,
                stop_price=None,
                time_in_force=current.time_in_force,
            )
        )
        assert [type(event) for event in produced] == [OrderAmended, OrderCanceled]
        assert engine.order(OrderId("reduce-to-filled")) is None

    def test_stale_amendment_is_rejected_after_another_amendment(self, engine: EngineState) -> None:
        engine.apply(submit(1, "stale-amend", OrderType.LIMIT, limit="50"))
        current = engine.order(OrderId("stale-amend"))
        assert current is not None
        stale = OrderAmendRequested(
            ts_ns=2,
            account_id=current.account_id,
            order_id=current.order_id,
            expected_quantity=current.quantity,
            expected_filled_quantity=current.filled_quantity,
            expected_limit_price=current.limit_price,
            expected_stop_price=current.stop_price,
            expected_time_in_force=current.time_in_force,
            quantity=Quantity.from_int(10),
            limit_price=Price.parse("51"),
            stop_price=None,
            time_in_force=current.time_in_force,
        )
        assert isinstance(engine.apply(stale)[0], OrderAmended)
        rejected = engine.apply(stale)
        assert len(rejected) == 1
        rejection = rejected[0]
        assert isinstance(rejection, OrderAmendRejected)
        assert "changed since it was loaded" in rejection.reason

    def test_amendment_cannot_change_another_accounts_order(self, engine: EngineState) -> None:
        engine.apply(submit(1, "tenant-amend", OrderType.LIMIT, limit="50", account=ALICE))
        current = engine.order(OrderId("tenant-amend"))
        assert current is not None
        event = OrderAmendRequested(
            ts_ns=2,
            account_id=BOB,
            order_id=current.order_id,
            expected_quantity=current.quantity,
            expected_filled_quantity=current.filled_quantity,
            expected_limit_price=current.limit_price,
            expected_stop_price=current.stop_price,
            expected_time_in_force=current.time_in_force,
            quantity=Quantity.from_int(10),
            limit_price=Price.parse("51"),
            stop_price=None,
            time_in_force=current.time_in_force,
        )
        rejected = engine.apply(event)
        assert len(rejected) == 1
        rejection = rejected[0]
        assert isinstance(rejection, OrderAmendRejected)
        assert "another account" in rejection.reason


class TestTriggerRiskRejection:
    def test_a_trigger_rejected_pending_order_cannot_fill_later(self, engine: EngineState) -> None:
        engine.apply(submit(1, "risk-stop", OrderType.STOP, side=Side.BUY, stop="101"))
        rejected = engine.apply(
            OrderTriggerRejectRequested(
                ts_ns=2,
                account_id=ALICE,
                order_id=OrderId("risk-stop"),
                reason="insufficient buying power at trigger",
            )
        )
        assert len(rejected) == 1
        assert isinstance(rejected[0], OrderRejected)
        assert engine.order(OrderId("risk-stop")) is None
        assert engine.apply(quote(3, "101", "102")) == []

    def test_partial_order_trigger_rejection_cancels_only_the_residual(
        self, engine: EngineState
    ) -> None:
        engine.apply(
            submit(1, "partial-risk-stop", OrderType.STOP, side=Side.BUY, quantity=10, stop="101")
        )
        fills = engine.apply(quote(2, "100", "101", ask_size=5))
        assert any(isinstance(event, OrderFilled) for event in fills)
        current = engine.order(OrderId("partial-risk-stop"))
        assert current is not None
        assert current.filled_quantity == Quantity.parse("5")

        rejected = engine.apply(
            OrderTriggerRejectRequested(
                ts_ns=3,
                account_id=ALICE,
                order_id=OrderId("partial-risk-stop"),
                reason="buying power fell before residual execution",
            )
        )
        assert len(rejected) == 1
        assert isinstance(rejected[0], OrderCanceled)
        assert engine.order(OrderId("partial-risk-stop")) is None


class TestMarketEventDeduplication:
    def test_duplicate_quote_cannot_fill_the_same_partial_order_twice(
        self, engine: EngineState
    ) -> None:
        engine.apply(
            submit(1, "quote-dedup", OrderType.LIMIT, side=Side.BUY, quantity=10, limit="100")
        )
        market = quote(2, "99", "100", ask_size=5)
        first = engine.apply(market)
        assert only(first, OrderFilled).quantity == Quantity.parse("5")

        assert engine.apply(market) == []
        order = engine.order(OrderId("quote-dedup"))
        assert order is not None
        assert order.leaves_quantity == Quantity.parse("5")

    def test_snapshot_preserves_trade_event_deduplication_key(self) -> None:
        engine = EngineState()
        engine.apply(
            submit(1, "trade-dedup", OrderType.LIMIT, side=Side.BUY, quantity=10, limit="100")
        )
        market = trade(2, "99", 5)
        engine.apply(market)

        restored = EngineState()
        restored.restore(engine.to_snapshot())
        assert restored.apply(market) == []
        # The persisted trade timestamp still rejects an older print after recovery.
        assert restored.apply(trade(1, "98", 10)) == []
        snapshot = restored.to_snapshot()
        assert snapshot["print_timestamps"] == [["AAPL", "2"]]
        assert snapshot["prints"] == [["AAPL", "99"]]
        assert snapshot["print_sizes"] == [["AAPL", "5"]]
        order = restored.order(OrderId("trade-dedup"))
        assert order is not None
        assert order.leaves_quantity == Quantity.parse("10")


class TestCancellation:
    def test_a_working_order_can_be_cancelled(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.LIMIT, limit="50"))
        cancelled = only(engine.apply(cancel(2, "o1")), OrderCanceled)
        assert cancelled.order_id == OrderId("o1")
        assert engine.order(OrderId("o1")) is None

    def test_cancelling_an_unknown_order_is_rejected(self, engine: EngineState) -> None:
        rejection = only(engine.apply(cancel(1, "ghost")), OrderCancelRejected)
        assert "unknown order id" in rejection.reason

    def test_cancelling_a_filled_order_is_rejected(self, engine: EngineState) -> None:
        """The race the state machine exists to make impossible."""
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=10))
        engine.apply(quote(2, "99", "101"))
        rejection = only(engine.apply(cancel(3, "o1")), OrderCancelRejected)
        assert "not working" in rejection.reason

    def test_another_account_cannot_cancel_your_order(self, engine: EngineState) -> None:
        """Checked in the engine as well as at the API: the core does not assume the
        layer above it got tenancy right."""
        engine.apply(submit(1, "o1", OrderType.LIMIT, limit="50", account=ALICE))
        rejection = only(engine.apply(cancel(2, "o1", account=BOB)), OrderCancelRejected)
        assert "belongs to another account" in rejection.reason
        assert engine.order(OrderId("o1")) is not None

    def test_a_cancelled_order_stops_filling(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET))
        engine.apply(cancel(2, "o1"))
        assert engine.apply(quote(3, "99", "101")) == []


class TestTimeInForce:
    def test_ioc_cancels_its_remainder_after_one_attempt(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=250, tif=TimeInForce.IOC))
        produced = engine.apply(quote(2, "99", "101", ask_size=100))
        assert kinds(produced) == ["OrderFilled", "OrderCanceled"]
        assert "IOC" in only(produced, OrderCanceled).reason
        assert engine.order(OrderId("o1")) is None

    def test_ioc_that_cannot_fill_is_simply_cancelled(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.LIMIT, limit="50", tif=TimeInForce.IOC))
        assert kinds(engine.apply(quote(2, "99", "101"))) == ["OrderCanceled"]

    def test_fok_is_cancelled_rather_than_partially_filled(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=250, tif=TimeInForce.FOK))
        produced = engine.apply(quote(2, "99", "101", ask_size=100))
        assert kinds(produced) == ["OrderCanceled"]
        assert "FOK" in only(produced, OrderCanceled).reason

    def test_fok_takes_a_complete_fill(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=100, tif=TimeInForce.FOK))
        assert kinds(engine.apply(quote(2, "99", "101", ask_size=100))) == ["OrderFilled"]

    @pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
    def test_trade_print_does_not_consume_one_shot_attempt(
        self, engine: EngineState, tif: TimeInForce
    ) -> None:
        engine.apply(submit(1, "print-safe", OrderType.MARKET, quantity=10, tif=tif))

        assert engine.apply(trade(2, "100", 500)) == []
        order = engine.order(OrderId("print-safe"))
        assert order is not None
        assert order.status is OrderStatus.PENDING

        produced = engine.apply(quote(3, "99", "101", ask_size=10))
        assert kinds(produced) == ["OrderFilled"]
        assert engine.order(OrderId("print-safe")) is None

    def test_stop_ioc_waits_until_trigger_then_cancels_unfilled_remainder(
        self, engine: EngineState
    ) -> None:
        engine.apply(
            submit(
                1,
                "stop-ioc",
                OrderType.STOP,
                side=Side.BUY,
                stop="105",
                quantity=10,
                tif=TimeInForce.IOC,
            )
        )

        assert engine.apply(quote(2, "103", "104", ask_size=10)) == []
        pending = engine.order(OrderId("stop-ioc"))
        assert pending is not None and not pending.triggered

        produced = engine.apply(quote(3, "104", "105", ask_size=4))
        assert kinds(produced) == ["OrderTriggered", "OrderFilled", "OrderCanceled"]
        assert only(produced, OrderFilled).quantity == Quantity.from_int(4)
        assert "IOC" in only(produced, OrderCanceled).reason
        assert engine.order(OrderId("stop-ioc")) is None

    def test_stop_limit_ioc_is_not_cancelled_before_trigger(self, engine: EngineState) -> None:
        engine.apply(
            submit(
                1,
                "stop-limit-ioc",
                OrderType.STOP_LIMIT,
                side=Side.SELL,
                stop="98",
                limit="97",
                quantity=10,
                tif=TimeInForce.IOC,
            )
        )

        assert engine.apply(quote(2, "99", "99.1")) == []
        pending = engine.order(OrderId("stop-limit-ioc"))
        assert pending is not None and not pending.triggered

        produced = engine.apply(quote(3, "90", "90.1"))
        assert kinds(produced) == ["OrderTriggered", "OrderCanceled"]
        assert "IOC" in only(produced, OrderCanceled).reason
        assert engine.order(OrderId("stop-limit-ioc")) is None

    def test_day_orders_survive_many_events(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.LIMIT, limit="50", tif=TimeInForce.DAY))
        for ts in range(2, 6):
            engine.apply(quote(ts, "99", "101"))
        assert engine.order(OrderId("o1")) is not None

    def test_day_order_expires_at_first_utc_midnight_after_acceptance(
        self, engine: EngineState
    ) -> None:
        day_ns = 86_400_000_000_000
        accepted_at = 10 * day_ns + 23 * 60 * 60 * 1_000_000_000
        engine.apply(
            submit(
                accepted_at, "expires-at-midnight", OrderType.LIMIT, limit="50", tif=TimeInForce.DAY
            )
        )

        before_midnight = engine.apply(OrderExpirySweep(ts_ns=11 * day_ns - 1))
        assert before_midnight == []
        assert engine.order(OrderId("expires-at-midnight")) is not None

        expired = engine.apply(OrderExpirySweep(ts_ns=11 * day_ns))
        assert len(expired) == 1
        event = only(expired, OrderExpired)
        assert event.order_id == OrderId("expires-at-midnight")
        assert "00:00 UTC" in event.reason
        assert engine.order(OrderId("expires-at-midnight")) is None

    def test_day_expiry_sweep_is_idempotent(self, engine: EngineState) -> None:
        day_ns = 86_400_000_000_000
        engine.apply(
            submit(day_ns, "expires-once", OrderType.LIMIT, limit="50", tif=TimeInForce.DAY)
        )
        sweep = OrderExpirySweep(ts_ns=2 * day_ns)
        first = engine.apply(sweep)
        second = engine.apply(sweep)
        assert len(first) == 1
        assert second == []

    def test_gtc_orders_do_not_expire_on_utc_sweep(self, engine: EngineState) -> None:
        day_ns = 86_400_000_000_000
        engine.apply(
            submit(day_ns, "gtc-survives", OrderType.LIMIT, limit="50", tif=TimeInForce.GTC)
        )
        assert engine.apply(OrderExpirySweep(ts_ns=3 * day_ns)) == []
        assert engine.order(OrderId("gtc-survives")) is not None

    def test_amending_gtc_to_day_starts_a_new_utc_expiry_window(self, engine: EngineState) -> None:
        day_ns = 86_400_000_000_000
        accepted_at = day_ns + 3_600_000_000_000
        engine.apply(
            submit(accepted_at, "amended-to-day", OrderType.LIMIT, limit="50", tif=TimeInForce.GTC)
        )
        current = engine.order(OrderId("amended-to-day"))
        assert current is not None
        amended_at = 2 * day_ns + 23 * 60 * 60 * 1_000_000_000
        amended = engine.apply(
            OrderAmendRequested(
                ts_ns=amended_at,
                account_id=current.account_id,
                order_id=current.order_id,
                expected_quantity=current.quantity,
                expected_filled_quantity=current.filled_quantity,
                expected_limit_price=current.limit_price,
                expected_stop_price=current.stop_price,
                expected_time_in_force=current.time_in_force,
                quantity=current.quantity,
                limit_price=current.limit_price,
                stop_price=current.stop_price,
                time_in_force=TimeInForce.DAY,
            )
        )
        assert len(amended) == 1
        assert engine.apply(OrderExpirySweep(ts_ns=3 * day_ns - 1)) == []
        expired = engine.apply(OrderExpirySweep(ts_ns=3 * day_ns))
        assert len(expired) == 1
        assert isinstance(expired[0], OrderExpired)


class TestReplayContract:
    """``apply`` must ignore its own output, so a whole journal replays safely."""

    OUTPUTS: ClassVar[list[Event]] = [
        OrderAccepted(ts_ns=1, account_id=ALICE, order_id=OrderId("x")),
        OrderRejected(ts_ns=1, account_id=ALICE, order_id=OrderId("x"), reason="r"),
        OrderCanceled(ts_ns=1, account_id=ALICE, order_id=OrderId("x"), reason="r"),
        OrderCancelRejected(ts_ns=1, account_id=ALICE, order_id=OrderId("x"), reason="r"),
        OrderTriggered(
            ts_ns=1, account_id=ALICE, order_id=OrderId("x"), trigger_price=Price.parse("1")
        ),
    ]

    @pytest.mark.parametrize("event", OUTPUTS, ids=lambda e: type(e).__name__)
    def test_engine_output_is_inert_on_replay(self, engine: EngineState, event: Event) -> None:
        assert engine.apply(event) == []

    def test_replaying_a_full_journal_reproduces_the_output(self) -> None:
        """The event-sourcing claim, stated as a test: outputs regenerate identically
        even when they are fed back in alongside the inputs."""
        inputs: list[Event] = [
            submit(1, "o1", OrderType.MARKET, quantity=250),
            quote(2, "99", "101", ask_size=100),
            submit(3, "o2", OrderType.LIMIT, limit="100", quantity=10),
            trade(4, "99.50", 500),
            quote(5, "98", "99"),
        ]

        live = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        journal: list[Event] = []
        for event in inputs:
            journal.append(event)
            journal.extend(live.apply(event))

        replayed = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        regenerated = replayed.apply_all(journal)

        assert regenerated == [e for e in journal if e not in inputs]
        assert replayed.to_snapshot() == live.to_snapshot()


class TestSnapshots:
    def test_round_trip_preserves_state(self, engine: EngineState) -> None:
        engine.apply(submit(1, "resting", OrderType.LIMIT, limit="50", quantity=10))
        engine.apply(submit(2, "stop", OrderType.STOP, side=Side.SELL, stop="40"))
        engine.apply(submit(3, "partial", OrderType.MARKET, quantity=250))
        engine.apply(quote(4, "99", "101", ask_size=100))

        snapshot = engine.to_snapshot()
        restored = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        restored.restore(snapshot)

        assert restored.to_snapshot() == snapshot
        assert restored.working_orders() == engine.working_orders()
        assert restored.last_quote(AAPL) == engine.last_quote(AAPL)

    def test_snapshot_preserves_position_protection_metadata(self, engine: EngineState) -> None:
        submitted = submit(1, "protected-order", OrderType.STOP, side=Side.SELL, stop="90")
        engine.apply(
            replace(
                submitted,
                position_id=PositionId("hedge-leg-42"),
                protection_group_id="protection-group-42",
            )
        )

        restored = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        restored.restore(engine.to_snapshot())

        order = restored.order(OrderId("protected-order"))
        assert order is not None
        assert order.position_id == PositionId("hedge-leg-42")
        assert order.protection_group_id == "protection-group-42"

    def test_a_restored_engine_carries_on_identically(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=250))
        engine.apply(quote(2, "99", "101", ask_size=100))

        restored = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        restored.restore(engine.to_snapshot())

        follow_up = quote(3, "99", "101", ask_size=100)
        assert restored.apply(follow_up) == engine.apply(follow_up)

    def test_counters_survive_so_fill_ids_stay_unique(self, engine: EngineState) -> None:
        """A reset counter would reissue fill-1 and collide in the ledger."""
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=250))
        engine.apply(quote(2, "99", "101", ask_size=100))

        restored = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), fee_model=ZeroFees())
        restored.restore(engine.to_snapshot())
        next_fill = only(restored.apply(quote(3, "99", "101", ask_size=100)), OrderFilled)
        assert str(next_fill.fill_id) == "fill-2"

    def test_snapshots_contain_no_floats(self, engine: EngineState) -> None:
        engine.apply(submit(1, "o1", OrderType.LIMIT, limit="99.995", quantity=3))
        engine.apply(quote(2, "99", "101"))

        def walk(value: object) -> None:
            assert not isinstance(value, float), f"float found in snapshot: {value!r}"
            if isinstance(value, dict):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        walk(engine.to_snapshot())

    @pytest.mark.parametrize(
        "broken",
        [
            {"arrival_seq": "1"},
            {"fill_seq": None},
            {"orders": {}},
            {"seen": [["only-one"]]},
        ],
    )
    def test_malformed_snapshots_are_refused(
        self, engine: EngineState, broken: dict[str, object]
    ) -> None:
        snapshot = engine.to_snapshot()
        snapshot.update(broken)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            EngineState().restore(snapshot)


class TestQueries:
    def test_working_orders_are_ordered_deterministically(self, engine: EngineState) -> None:
        engine.apply(submit(1, "msft", OrderType.MARKET, instrument=MSFT))
        engine.apply(submit(2, "aapl", OrderType.MARKET, instrument=AAPL))
        assert [str(o.order_id) for o in engine.working_orders()] == ["aapl", "msft"]

    def test_last_quote_is_remembered_per_instrument(self, engine: EngineState) -> None:
        assert engine.last_quote(AAPL) is None
        engine.apply(quote(1, "99", "101"))
        remembered = engine.last_quote(AAPL)
        assert isinstance(remembered, MarketQuote)
        assert remembered.ask == Price.parse("101")
        assert engine.last_quote(MSFT) is None

    def test_unknown_orders_return_none(self, engine: EngineState) -> None:
        assert engine.order(OrderId("nope")) is None

    def test_the_default_model_is_the_realistic_one(self) -> None:
        """A default of NoSlippage would silently make every demo optimistic."""
        assert isinstance(EngineState().fill_model, QuoteDrivenFillModel)
        engine = EngineState()
        engine.apply(submit(1, "o1", OrderType.MARKET, quantity=10))
        fill = only(engine.apply(quote(2, "99", "101")), OrderFilled)
        assert fill.price > Price.parse("101")
