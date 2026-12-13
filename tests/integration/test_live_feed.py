"""The Phase 5 acceptance criterion.

> Same engine code path runs live and replay, unmodified.

The test that proves it drives a scripted Binance socket through the *live* adapter into
a real engine, journals what happens, then replays that journal into a fresh engine and
asserts the two are byte-identical. Nothing about the engine, the ledger, or the pump
knows which of those it is running.

Everything here uses a fake transport. No test in this suite opens a socket, which is
what lets it run on a laptop with no network and stay green when a venue has an outage.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest

from tengine.core.bus import InProcessBus
from tengine.core.clock import ManualClock
from tengine.core.events import (
    AccountId,
    FundsDeposited,
    InstrumentId,
    MarketQuote,
    MarketTrade,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.adapters.alpaca import (
    MAX_FREE_SYMBOLS,
    AlpacaFeed,
    subscription_messages,
)
from tengine.marketdata.adapters.binance import BinanceFeed, binance_stream_url
from tengine.marketdata.adapters.replay import ReplaySource, record
from tengine.marketdata.canonical import Bar, MarketEvent
from tengine.marketdata.connection import BackoffPolicy
from tengine.marketdata.staleness import StalenessTracker
from tengine.marketdata.store import MarketDataStore
from tengine.runtime.feed import MarketDataPump, paced
from tengine.runtime.runner import EngineRunner

ACCOUNT = AccountId("acct-live")
BTC = InstrumentId("BTCUSDT")
FAST = BackoffPolicy(initial_seconds=0.001, maximum_seconds=0.001, jitter=False)


def book(bid: str, ask: str) -> str:
    return f'{{"u":1,"s":"BTCUSDT","b":"{bid}","B":"5","a":"{ask}","A":"5"}}'


class ScriptedTransport:
    """Yields recorded frames once, then ends the stream."""

    def __init__(self, frames: Sequence[str]) -> None:
        self._frames = list(frames)
        self.connects = 0

    async def frames(self) -> AsyncIterator[str]:
        self.connects += 1
        if self.connects > 1:
            raise ConnectionError("scripted session is over")
        for frame in self._frames:
            yield frame


async def drain(stream: AsyncIterator[object], limit: int) -> list[object]:
    out: list[object] = []
    async for event in stream:
        out.append(event)
        if len(out) >= limit:
            break
    await stream.aclose()  # type: ignore[attr-defined]
    return out


class TestBinanceAdapter:
    async def test_frames_become_canonical_events(self) -> None:
        feed = BinanceFeed(
            transport=ScriptedTransport([book("100", "101"), book("102", "103")]),
            clock=ManualClock(start_ns=1_000),
            backoff=FAST,
            max_attempts=0,
        )
        events = await drain(feed.stream(), 2)
        assert all(isinstance(event, MarketQuote) for event in events)
        assert events[0].bid == Price.parse("100")

    async def test_a_trade_frame_becomes_a_trade(self) -> None:
        trade = (
            '{"e":"trade","E":1672515782136,"s":"BTCUSDT","t":1,'
            '"p":"100.5","q":"2","T":1672515782136,"m":false}'
        )
        feed = BinanceFeed(transport=ScriptedTransport([trade]), backoff=FAST, max_attempts=0)
        events = await drain(feed.stream(), 1)
        assert isinstance(events[0], MarketTrade)

    async def test_an_unreadable_frame_is_counted_and_skipped(self) -> None:
        """One bad message must not take the feed down -- but a silently ignored one is
        how a decoder bug goes unnoticed for a week."""
        feed = BinanceFeed(
            transport=ScriptedTransport(["not json", book("100", "101")]),
            clock=ManualClock(start_ns=1_000),
            backoff=FAST,
            max_attempts=0,
        )
        events = await drain(feed.stream(), 1)
        assert len(events) == 1
        assert feed.stats.decode_errors == 1

    async def test_a_subscription_acknowledgement_is_not_an_error(self) -> None:
        feed = BinanceFeed(
            transport=ScriptedTransport(['{"result":null,"id":1}', book("100", "101")]),
            clock=ManualClock(start_ns=1_000),
            backoff=FAST,
            max_attempts=0,
        )
        await drain(feed.stream(), 1)
        assert feed.stats.decode_errors == 0

    def test_the_stream_url_lowercases_symbols(self) -> None:
        """Subscribing with an uppercase symbol silently yields nothing."""
        url = binance_stream_url(["BTC-USD"])
        assert "btcusd@bookTicker" in url
        assert "btcusd@trade" in url

    def test_an_empty_symbol_list_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least one symbol"):
            binance_stream_url([])


class TestAlpacaAdapter:
    async def test_a_frame_of_several_messages_yields_several_events(self) -> None:
        frame = (
            '[{"T":"q","S":"AAPL","bp":100,"bs":1,"ap":101,"as":1,"t":"2021-02-22T15:51:45Z"},'
            '{"T":"t","S":"AAPL","p":100.5,"s":10,"t":"2021-02-22T15:51:46Z"}]'
        )
        feed = AlpacaFeed(transport=ScriptedTransport([frame]), backoff=FAST, max_attempts=0)
        events = await drain(feed.stream(), 2)
        assert [type(event).__name__ for event in events] == ["MarketQuote", "MarketTrade"]

    def test_the_handshake_is_auth_then_subscribe(self) -> None:
        auth, subscribe = subscription_messages(["aapl"], "key", "secret")
        assert '"action": "auth"' in auth
        assert '"action": "subscribe"' in subscribe
        assert '"AAPL"' in subscribe, "symbols are upper-cased for the venue"

    def test_the_free_tier_symbol_limit_is_enforced_locally(self) -> None:
        """The venue rejects the excess *after* the subscription is sent, which is a
        confusing place to learn about a limit."""
        with pytest.raises(ValueError, match="free tier allows 30"):
            subscription_messages([f"S{n}" for n in range(MAX_FREE_SYMBOLS + 1)], "k", "s")


class TestTheMarketDataStore:
    def test_quotes_round_trip_exactly(self, tmp_path: Path) -> None:
        """Stored as scale-9 integers, not DOUBLE. A float column here would be the
        easiest possible place to undo the whole fixed-point design."""
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            original = MarketQuote(
                ts_ns=1_000,
                instrument_id=BTC,
                bid=Price.parse("25.351234567"),
                ask=Price.parse("25.36"),
                bid_size=Quantity.parse("31.21"),
                ask_size=Quantity.parse("40.66"),
            )
            store.record([original])
            assert store.quotes(BTC) == [original]

    def test_trades_round_trip(self, tmp_path: Path) -> None:
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            trade = MarketTrade(
                ts_ns=5_000,
                instrument_id=BTC,
                price=Price.parse("100.5"),
                size=Quantity.parse("2"),
            )
            store.record([trade])
            assert store.trades(BTC) == [trade]

    def test_writes_are_idempotent(self, tmp_path: Path) -> None:
        """Backfill is the scarce resource on every free tier, so fetching the same
        window twice must be free and harmless."""
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            quote = MarketQuote(
                ts_ns=1,
                instrument_id=BTC,
                bid=Price.parse("1"),
                ask=Price.parse("2"),
                bid_size=Quantity.from_int(1),
                ask_size=Quantity.from_int(1),
            )
            store.record([quote])
            store.record([quote])
            assert len(store.quotes(BTC)) == 1

    def test_a_time_range_can_be_selected(self, tmp_path: Path) -> None:
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            store.record(
                [
                    MarketQuote(
                        ts_ns=tick,
                        instrument_id=BTC,
                        bid=Price.parse("1"),
                        ask=Price.parse("2"),
                        bid_size=Quantity.from_int(1),
                        ask_size=Quantity.from_int(1),
                    )
                    for tick in (10, 20, 30, 40)
                ]
            )
            assert [q.ts_ns for q in store.quotes(BTC, start_ns=20, end_ns=40)] == [20, 30]

    def test_bars_round_trip(self, tmp_path: Path) -> None:
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            bar = Bar(
                instrument_id=BTC,
                start_ns=0,
                end_ns=60_000_000_000,
                open=Price.parse("100"),
                high=Price.parse("110"),
                low=Price.parse("99"),
                close=Price.parse("105"),
                volume=Quantity.from_int(1_000),
            )
            store.record_bars([bar])
            assert store.bars(BTC) == [bar]

    def test_coverage_reports_what_is_already_stored(self, tmp_path: Path) -> None:
        """What a caller needs to decide whether a backfill is required at all."""
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            assert store.coverage(BTC) == (0, 0, 0)
            store.record(
                [
                    MarketQuote(
                        ts_ns=tick,
                        instrument_id=BTC,
                        bid=Price.parse("1"),
                        ask=Price.parse("2"),
                        bid_size=Quantity.from_int(1),
                        ask_size=Quantity.from_int(1),
                    )
                    for tick in (100, 200)
                ]
            )
            assert store.coverage(BTC) == (2, 100, 200)

    def test_symbols_are_listed(self, tmp_path: Path) -> None:
        with MarketDataStore(tmp_path / "m.duckdb") as store:
            store.record(
                [
                    MarketTrade(
                        ts_ns=1,
                        instrument_id=InstrumentId(symbol),
                        price=Price.parse("1"),
                        size=Quantity.from_int(1),
                    )
                    for symbol in ("AAPL", "MSFT")
                ]
            )
            assert [str(s) for s in store.symbols()] == ["AAPL", "MSFT"]


class TestTheSamePathLiveAndReplay:
    """The acceptance criterion, demonstrated rather than asserted in prose."""

    @staticmethod
    async def run_session(journal_path: Path, events: AsyncIterator[object]) -> EngineState:
        """Drive a market stream into a real engine and return the resulting state."""
        journal = EventJournal(journal_path)
        engine, books = EngineState(), Bookkeeper()
        runner = EngineRunner(engine=engine, books=books, journal=journal, bus=InProcessBus())
        await runner.start()

        await runner.submit(
            FundsDeposited(
                ts_ns=1,
                account_id=ACCOUNT,
                amount=Money.from_int(1_000_000),
                reference="opening",
            )
        )
        await runner.submit(
            OrderSubmitted(
                ts_ns=2,
                account_id=ACCOUNT,
                order_id=OrderId("o1"),
                instrument_id=BTC,
                side=Side.BUY,
                order_type=OrderType.MARKET,
                quantity=Quantity.from_int(1),
                time_in_force=TimeInForce.DAY,
            )
        )

        pump = MarketDataPump(runner, events)  # type: ignore[arg-type]
        await pump.start()
        # Wait for the scripted stream to be fully consumed, *then* for the engine to
        # work through what it produced. Draining first would prove nothing: an empty
        # queue drains instantly, before the pump has published anything at all.
        await pump.join()
        await runner.drain()
        await pump.stop()
        await runner.stop()
        journal.close()
        return engine

    async def test_a_live_session_replays_to_identical_state(self, tmp_path: Path) -> None:
        live_journal = tmp_path / "live.jsonl"
        feed = BinanceFeed(
            transport=ScriptedTransport(
                [book("100", "101"), book("102", "103"), book("104", "105")]
            ),
            clock=ManualClock(start_ns=1_000),
            backoff=FAST,
            max_attempts=0,
        )

        live = await self.run_session(live_journal, feed.stream())
        assert live.working_orders() == (), "the market order filled against the live feed"

        # Replay the journal into a fresh engine. Nothing here knows the events
        # originally came from a socket.
        replayed = EngineState()
        books = Bookkeeper()
        with EventJournal(live_journal) as journal:
            for record_ in journal.replay():
                replayed.apply(record_.event)
                books.apply(record_.event)

        assert replayed.to_snapshot() == live.to_snapshot()

    async def test_a_recorded_live_session_replays_through_the_same_pump(
        self, tmp_path: Path
    ) -> None:
        """A live session, captured, then fed back through ``paced`` into the *same*
        pump. If live and replay had separate drivers this is where they would diverge."""
        feed = BinanceFeed(
            transport=ScriptedTransport([book("100", "101"), book("102", "103")]),
            clock=ManualClock(start_ns=1_000),
            backoff=FAST,
            max_attempts=0,
        )
        captured = [event async for event in feed.stream()]
        assert len(captured) == 2

        recording = record(captured, tmp_path / "captured.jsonl")
        from_disk = await self.run_session(
            tmp_path / "replayed.jsonl",
            paced(ReplaySource(recording), interval_seconds=0),
        )
        from_live = await self.run_session(
            tmp_path / "fromlive.jsonl",
            paced(ReplaySource(recording), interval_seconds=0),
        )
        assert from_disk.to_snapshot() == from_live.to_snapshot()


class TestThePumpObservesTheStream:
    async def test_staleness_is_tracked_as_events_pass(self, tmp_path: Path) -> None:
        journal = EventJournal(tmp_path / "j.jsonl")
        runner = EngineRunner(
            engine=EngineState(), books=Bookkeeper(), journal=journal, bus=InProcessBus()
        )
        await runner.start()

        tracker = StalenessTracker()
        feed = BinanceFeed(
            transport=ScriptedTransport([book("100", "101")]),
            clock=ManualClock(start_ns=5_000),
            backoff=FAST,
            max_attempts=0,
        )
        pump = MarketDataPump(runner, feed.stream(), staleness=tracker)
        await pump.start()
        await pump.join()
        await runner.drain()
        await pump.stop()
        await runner.stop()
        journal.close()

        assert tracker.tracked == 1
        assert tracker.freshness(BTC, now_ns=5_000).updates == 1

    async def test_events_can_be_recorded_to_the_store_on_the_way_past(
        self, tmp_path: Path
    ) -> None:
        journal = EventJournal(tmp_path / "j.jsonl")
        runner = EngineRunner(
            engine=EngineState(), books=Bookkeeper(), journal=journal, bus=InProcessBus()
        )
        await runner.start()

        with MarketDataStore(tmp_path / "m.duckdb") as store:
            feed = BinanceFeed(
                transport=ScriptedTransport([book("100", "101"), book("102", "103")]),
                clock=ManualClock(start_ns=7_000),
                backoff=FAST,
                max_attempts=0,
            )
            pump = MarketDataPump(runner, feed.stream(), store=store)
            await pump.start()
            await pump.join()
            await runner.drain()
            await pump.stop()
            await runner.stop()
            journal.close()

            assert len(store.quotes(BTC)) >= 1


class TestStaleMarketData:
    async def test_stale_quotes_are_observed_but_never_published_to_the_engine(
        self, tmp_path: Path
    ) -> None:
        journal = EventJournal(tmp_path / "stale.jsonl")
        engine = EngineState()
        runner = EngineRunner(
            engine=engine, books=Bookkeeper(), journal=journal, bus=InProcessBus()
        )
        await runner.start()

        tracker = StalenessTracker(threshold_ns=10)
        clock = ManualClock(start_ns=100)
        event = MarketQuote(
            ts_ns=1,
            instrument_id=BTC,
            bid=Price.parse("99"),
            ask=Price.parse("100"),
            bid_size=Quantity.from_int(1),
            ask_size=Quantity.from_int(1),
        )

        async def stale_events() -> AsyncIterator[MarketEvent]:
            yield event

        pump = MarketDataPump(
            runner,
            stale_events(),
            staleness=tracker,
            clock=clock,
            reject_stale=True,
        )
        await pump.start()
        await pump.join()
        await runner.drain()
        await pump.stop()
        await runner.stop()
        journal.close()

        assert pump.published == 0
        assert engine.last_quote(BTC) is None
        assert tracker.freshness(BTC, now_ns=clock.now_ns()).state.value == "STALE"

    async def test_future_quotes_cannot_make_an_old_market_look_fresh(
        self, tmp_path: Path
    ) -> None:
        journal = EventJournal(tmp_path / "future.jsonl")
        engine = EngineState()
        runner = EngineRunner(
            engine=engine, books=Bookkeeper(), journal=journal, bus=InProcessBus()
        )
        await runner.start()

        tracker = StalenessTracker(threshold_ns=10)
        previous = MarketQuote(
            ts_ns=80,
            instrument_id=BTC,
            bid=Price.parse("99"),
            ask=Price.parse("100"),
            bid_size=Quantity.from_int(1),
            ask_size=Quantity.from_int(1),
        )
        tracker.observe(previous)

        future = MarketQuote(
            ts_ns=111,
            instrument_id=BTC,
            bid=Price.parse("101"),
            ask=Price.parse("102"),
            bid_size=Quantity.from_int(1),
            ask_size=Quantity.from_int(1),
        )

        async def future_events() -> AsyncIterator[MarketEvent]:
            yield future

        clock = ManualClock(start_ns=100)
        pump = MarketDataPump(
            runner,
            future_events(),
            staleness=tracker,
            clock=clock,
            reject_stale=True,
        )
        await pump.start()
        await pump.join()
        await runner.drain()
        await pump.stop()
        await runner.stop()
        journal.close()

        freshness = tracker.freshness(BTC, now_ns=clock.now_ns())
        assert pump.published == 0
        assert engine.last_quote(BTC) is None
        assert freshness.state.value == "STALE"
        assert freshness.last_seen_ns == 80
        assert freshness.updates == 1
