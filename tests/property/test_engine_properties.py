"""Properties the engine must hold for *any* input, not just the scripted ones.

The golden fixtures pin behaviour on sequences someone thought of. These assert the
invariants that must survive sequences nobody thought of -- which is where the
interesting fill bugs live, because the ones you can imagine are already in a fixture.
"""

from __future__ import annotations

import tempfile
from collections import defaultdict
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tengine.core.events import (
    AccountId,
    Event,
    InstrumentId,
    MarketQuote,
    MarketTrade,
    OrderCanceled,
    OrderFilled,
    OrderId,
    OrderRejected,
    OrderStatus,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
    encode_event,
)
from tengine.core.fixed import Price, Quantity
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState

AAPL = InstrumentId("AAPL")
ACCOUNT = AccountId("acct-prop")
TICK = 10_000_000  # 0.01 at scale 9

# Prices are drawn on tick boundaries in a band around 100, so orders and quotes
# actually interact. Uniformly random money would put every limit so far from every
# quote that nothing ever fills, and the suite would pass by doing nothing.
raw_prices = st.integers(min_value=9_000, max_value=11_000).map(lambda ticks: ticks * TICK)
prices = raw_prices.map(Price)
quantities = st.integers(min_value=1, max_value=500).map(Quantity.from_int)

CONFIGURED = settings(
    max_examples=150,
    deadline=None,  # CI machines stall; a slow example is not a failing one.
    suppress_health_check=[HealthCheck.too_slow],
)


@st.composite
def submissions(draw: st.DrawFn, order_id: str) -> OrderSubmitted:
    order_type = draw(st.sampled_from(OrderType))
    needs_limit = order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
    needs_stop = order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
    return OrderSubmitted(
        ts_ns=draw(st.integers(min_value=0, max_value=1_000)),
        account_id=ACCOUNT,
        order_id=OrderId(order_id),
        instrument_id=AAPL,
        side=draw(st.sampled_from(Side)),
        order_type=order_type,
        quantity=draw(quantities),
        time_in_force=draw(st.sampled_from(TimeInForce)),
        limit_price=draw(prices) if needs_limit else None,
        stop_price=draw(prices) if needs_stop else None,
    )


@st.composite
def market_events(draw: st.DrawFn) -> MarketQuote | MarketTrade:
    ts_ns = draw(st.integers(min_value=1_000, max_value=100_000))
    if draw(st.booleans()):
        bid_raw = draw(raw_prices)
        spread = draw(st.integers(min_value=1, max_value=10)) * TICK
        return MarketQuote(
            ts_ns=ts_ns,
            instrument_id=AAPL,
            bid=Price(bid_raw),
            ask=Price(bid_raw + spread),
            bid_size=draw(quantities),
            ask_size=draw(quantities),
        )
    return MarketTrade(ts_ns=ts_ns, instrument_id=AAPL, price=draw(prices), size=draw(quantities))


@st.composite
def sessions(draw: st.DrawFn) -> list[Event]:
    """A handful of orders, then a stream of market events they can interact with."""
    count = draw(st.integers(min_value=1, max_value=5))
    events: list[Event] = [draw(submissions(f"o{i}")) for i in range(count)]
    events.extend(draw(st.lists(market_events(), min_size=1, max_size=12)))
    return events


def run(events: list[Event]) -> list[Event]:
    return EngineState().apply_all(events)


class TestDeterminism:
    @CONFIGURED
    @given(sessions())
    def test_two_engines_agree(self, events: list[Event]) -> None:
        """The claim the whole design rests on. If this ever fails, the golden
        fixtures are meaningless and so is 'replay the journal to reproduce the bug'."""
        assert run(events) == run(events)

    @CONFIGURED
    @given(sessions())
    def test_replaying_the_journal_rebuilds_the_same_state(self, events: list[Event]) -> None:
        live = EngineState()
        journal: list[Event] = []
        for event in events:
            journal.append(event)
            journal.extend(live.apply(event))

        replayed = EngineState()
        replayed.apply_all(journal)
        assert replayed.to_snapshot() == live.to_snapshot()

    @CONFIGURED
    @given(sessions())
    def test_a_snapshot_round_trips(self, events: list[Event]) -> None:
        engine = EngineState()
        engine.apply_all(events)
        snapshot = engine.to_snapshot()

        restored = EngineState()
        restored.restore(snapshot)
        assert restored.to_snapshot() == snapshot
        assert restored.working_orders() == engine.working_orders()

    @CONFIGURED
    @given(sessions())
    def test_a_restored_engine_behaves_identically(self, events: list[Event]) -> None:
        """Recovery is only real if the recovered engine keeps making the same decisions."""
        engine = EngineState()
        engine.apply_all(events)

        restored = EngineState()
        restored.restore(engine.to_snapshot())

        follow_up = MarketQuote(
            ts_ns=1_000_000,
            instrument_id=AAPL,
            bid=Price(100 * TICK * 100),
            ask=Price(100 * TICK * 100 + TICK),
            bid_size=Quantity.from_int(1_000),
            ask_size=Quantity.from_int(1_000),
        )
        assert restored.apply(follow_up) == engine.apply(follow_up)


class TestFillInvariants:
    @CONFIGURED
    @given(sessions())
    def test_no_order_is_ever_overfilled(self, events: list[Event]) -> None:
        submitted = {e.order_id: e.quantity for e in events if isinstance(e, OrderSubmitted)}
        totals: dict[OrderId, Quantity] = defaultdict(Quantity.zero)
        for event in run(events):
            if isinstance(event, OrderFilled):
                totals[event.order_id] = totals[event.order_id] + event.quantity

        for order_id, total in totals.items():
            assert total <= submitted[order_id], f"{order_id} overfilled"

    @CONFIGURED
    @given(sessions())
    def test_leaves_quantity_is_consistent(self, events: list[Event]) -> None:
        submitted = {e.order_id: e.quantity for e in events if isinstance(e, OrderSubmitted)}
        running: dict[OrderId, Quantity] = defaultdict(Quantity.zero)
        for event in run(events):
            if isinstance(event, OrderFilled):
                running[event.order_id] = running[event.order_id] + event.quantity
                expected = submitted[event.order_id] - running[event.order_id]
                assert event.leaves_quantity == expected

    @CONFIGURED
    @given(sessions())
    def test_limits_are_never_breached(self, events: list[Event]) -> None:
        """A fill outside its limit is a fabricated price -- the order asked for a cap
        and the engine has to honour it however the slippage model behaves."""
        limits = {
            e.order_id: (e.side, e.limit_price)
            for e in events
            if isinstance(e, OrderSubmitted) and e.limit_price is not None
        }
        for event in run(events):
            if not isinstance(event, OrderFilled) or event.order_id not in limits:
                continue
            side, limit = limits[event.order_id]
            assert limit is not None
            if side.is_buy:
                assert event.price <= limit, f"buy filled above its limit: {event}"
            else:
                assert event.price >= limit, f"sell filled below its limit: {event}"

    @CONFIGURED
    @given(sessions())
    def test_fills_are_positive(self, events: list[Event]) -> None:
        for event in run(events):
            if isinstance(event, OrderFilled):
                assert event.quantity.is_positive
                assert event.price.is_positive

    @CONFIGURED
    @given(sessions())
    def test_nothing_fills_after_a_terminal_event(self, events: list[Event]) -> None:
        """The race the state machine exists to prevent, asserted end to end."""
        terminal: set[OrderId] = set()
        for event in run(events):
            if isinstance(event, OrderFilled):
                assert event.order_id not in terminal, f"fill after termination: {event}"
                if event.leaves_quantity.is_zero:
                    terminal.add(event.order_id)
            elif isinstance(event, OrderCanceled | OrderRejected):
                terminal.add(event.order_id)

    @CONFIGURED
    @given(sessions())
    def test_rejected_orders_never_fill(self, events: list[Event]) -> None:
        produced = run(events)
        rejected = {e.order_id for e in produced if isinstance(e, OrderRejected)}
        filled = {e.order_id for e in produced if isinstance(e, OrderFilled)}
        assert not (rejected & filled)

    @CONFIGURED
    @given(sessions())
    def test_fill_ids_are_unique(self, events: list[Event]) -> None:
        """Duplicate ids would double-post in the Phase 2 ledger."""
        ids = [e.fill_id for e in run(events) if isinstance(e, OrderFilled)]
        assert len(ids) == len(set(ids))

    @CONFIGURED
    @given(sessions())
    def test_only_untriggered_stops_may_retain_one_shot_time_in_force(
        self, events: list[Event]
    ) -> None:
        """A one-shot order survives only while its stop condition is still pending.

        Trade prints are informational, and an untriggered stop is not yet executable.
        Once a two-sided quote triggers it, the same quote is its sole IOC/FOK attempt.
        """
        engine = EngineState()
        for event in events:
            if isinstance(event, MarketQuote):
                previous = engine.last_quote(event.instrument_id)
                executable = previous is None or (
                    event.ts_ns >= previous.ts_ns and event != previous
                )
                engine.apply(event)
                if executable:
                    for order in engine.working_orders():
                        if (
                            order.instrument_id == event.instrument_id
                            and order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK)
                        ):
                            assert order.needs_trigger, (
                                f"executable one-shot order survived its quote attempt: {order}"
                            )
            else:
                engine.apply(event)

    @CONFIGURED
    @given(sessions())
    def test_working_orders_are_never_terminal(self, events: list[Event]) -> None:
        engine = EngineState()
        engine.apply_all(events)
        for order in engine.working_orders():
            assert not order.status.is_terminal
            assert order.filled_quantity < order.quantity


class TestEncoding:
    @CONFIGURED
    @given(sessions())
    def test_output_encodes_without_floats(self, events: list[Event]) -> None:
        for event in run(events):
            payload = encode_event(event)["payload"]
            assert isinstance(payload, dict)
            assert not any(isinstance(value, float) for value in payload.values())


class TestJournalDurability:
    """Recovery over a real file on disk, which the in-memory tests cannot cover.

    A temporary directory is created inside the test rather than taken as a fixture:
    pytest's ``tmp_path`` is function-scoped, so Hypothesis would hand every generated
    example the same directory and each one would append to the previous example's
    journal.
    """

    @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(sessions())
    def test_state_rebuilt_from_disk_matches(self, events: list[Event]) -> None:
        live = EngineState()
        written: list[Event] = []
        for event in events:
            written.append(event)
            written.extend(live.apply(event))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            with EventJournal(path) as journal:
                journal.append_all(written)

            recovered = EngineState()
            with EventJournal(path) as journal:
                recovered.apply_all([record.event for record in journal.replay()])

        assert recovered.to_snapshot() == live.to_snapshot()


class TestOrderStatusReachability:
    @CONFIGURED
    @given(sessions())
    def test_every_working_order_is_pending_or_partial(self, events: list[Event]) -> None:
        engine = EngineState()
        engine.apply_all(events)
        for order in engine.working_orders():
            assert order.status in (OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED)
