"""Market-data sources: the canonical schema, the synthetic feed, and replay."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from tengine.core.events import Event, InstrumentId, MarketQuote, MarketTrade, OrderType
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.adapters.base import MarketDataSource
from tengine.marketdata.adapters.replay import ReplaySource, record
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.marketdata.canonical import Bar
from tests.support import AAPL, MSFT, canonical, quote, submit, trade


def bar(**overrides: object) -> Bar:
    defaults: dict[str, object] = {
        "instrument_id": AAPL,
        "start_ns": 0,
        "end_ns": 1_000,
        "open": Price.parse("100"),
        "high": Price.parse("101"),
        "low": Price.parse("99"),
        "close": Price.parse("100.50"),
        "volume": Quantity.from_int(1_000),
    }
    return Bar(**(defaults | overrides))  # type: ignore[arg-type]


class TestBar:
    def test_a_well_formed_bar_is_accepted(self) -> None:
        assert bar().close == Price.parse("100.50")

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"end_ns": 0}, "at or before its start"),
            ({"high": Price.parse("98")}, "below its low"),
            ({"open": Price.parse("102")}, "outside"),
            ({"close": Price.parse("98")}, "outside"),
            ({"volume": Quantity.from_int(-1)}, "cannot be negative"),
        ],
    )
    def test_incoherent_bars_are_refused(self, overrides: dict[str, object], match: str) -> None:
        """A bar whose open sits outside its range is corrupt data, and silently storing
        it means a chart that lies and a backtest built on the lie."""
        with pytest.raises(ValueError, match=match):
            bar(**overrides)


class TestSyntheticFeed:
    def test_the_same_seed_gives_the_same_stream(self) -> None:
        """The property the golden fixtures depend on."""
        feed = SyntheticFeed(instrument_id=AAPL, steps=50, seed=7)
        assert canonical(list(feed.stream())) == canonical(list(feed.stream()))

    def test_different_seeds_give_different_streams(self) -> None:
        one = SyntheticFeed(instrument_id=AAPL, steps=50, seed=1)
        two = SyntheticFeed(instrument_id=AAPL, steps=50, seed=2)
        assert canonical(list(one.stream())) != canonical(list(two.stream()))

    def test_prices_land_on_tick_boundaries(self) -> None:
        """Sub-penny prices would let limit orders fill where no venue would print."""
        feed = SyntheticFeed(instrument_id=AAPL, steps=200, seed=3)
        tick = feed.tick.raw
        for event in feed.stream():
            if isinstance(event, MarketQuote):
                assert event.bid.raw % tick == 0
                assert event.ask.raw % tick == 0
            else:
                assert event.price.raw % tick == 0

    def test_the_spread_is_never_crossed(self) -> None:
        feed = SyntheticFeed(instrument_id=AAPL, steps=200, seed=4)
        for event in feed.stream():
            if isinstance(event, MarketQuote):
                assert event.bid < event.ask

    def test_prices_stay_positive_under_heavy_downward_drift(self) -> None:
        """A price must not walk through zero, whatever the drift."""
        feed = SyntheticFeed(
            instrument_id=AAPL,
            steps=500,
            seed=5,
            start_price=Price.parse("1.00"),
            drift_ticks_per_100_steps=-500,
        )
        for event in feed.stream():
            if isinstance(event, MarketQuote):
                assert event.bid.is_positive

    def test_timestamps_never_go_backwards(self) -> None:
        feed = SyntheticFeed(instrument_id=AAPL, steps=200, seed=6)
        stamps = [event.ts_ns for event in feed.stream()]
        assert stamps == sorted(stamps)

    def test_a_print_always_follows_its_quote(self) -> None:
        """The engine must see the quote first; that is the real-world ordering."""
        feed = SyntheticFeed(instrument_id=AAPL, steps=200, seed=8, trade_percent=100)
        events = list(feed.stream())
        for previous, current in itertools.pairwise(events):
            if isinstance(current, MarketTrade):
                assert isinstance(previous, MarketQuote)
                assert current.ts_ns > previous.ts_ns

    def test_prints_land_on_a_touch(self) -> None:
        feed = SyntheticFeed(instrument_id=AAPL, steps=200, seed=9, trade_percent=100)
        last: MarketQuote | None = None
        for event in feed.stream():
            if isinstance(event, MarketQuote):
                last = event
            else:
                assert last is not None
                assert event.price in (last.bid, last.ask)

    def test_drift_accumulates_exactly(self) -> None:
        """A rate below one tick per step must still apply, not round away to nothing."""
        flat = SyntheticFeed(instrument_id=AAPL, steps=300, seed=11, volatility_ticks=0)
        rising = SyntheticFeed(
            instrument_id=AAPL,
            steps=300,
            seed=11,
            volatility_ticks=0,
            drift_ticks_per_100_steps=25,
        )
        assert [e for e in flat.stream()][-1].ts_ns == [e for e in rising.stream()][-1].ts_ns
        flat_last = [e for e in flat.stream() if isinstance(e, MarketQuote)][-1]
        rising_last = [e for e in rising.stream() if isinstance(e, MarketQuote)][-1]
        assert rising_last.bid > flat_last.bid

    def test_no_steps_yields_nothing(self) -> None:
        assert list(SyntheticFeed(instrument_id=AAPL, steps=0).stream()) == []

    def test_it_satisfies_the_protocol(self) -> None:
        assert isinstance(SyntheticFeed(instrument_id=AAPL), MarketDataSource)

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"steps": -1}, "cannot be negative"),
            ({"tick": Price.zero()}, "tick must be positive"),
            ({"start_price": Price.zero()}, "start price must be positive"),
            ({"start_price": Price.parse("100.005")}, "not a multiple of tick"),
            ({"half_spread_ticks": -1}, "half spread cannot be negative"),
            ({"volatility_ticks": -1}, "volatility cannot be negative"),
            ({"size_multiple": 0}, "at least 1"),
            ({"trade_percent": 101}, "must be in 0..100"),
            ({"interval_ns": 0}, "interval must be positive"),
        ],
    )
    def test_incoherent_configuration_is_refused(
        self, kwargs: dict[str, object], match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            SyntheticFeed(instrument_id=AAPL, **kwargs)  # type: ignore[arg-type]


class TestReplaySource:
    def test_a_recording_round_trips(self, tmp_path: Path) -> None:
        original = list(SyntheticFeed(instrument_id=AAPL, steps=40, seed=12).stream())
        path = record(original, tmp_path / "feed.jsonl")
        assert canonical(list(ReplaySource(path).stream())) == canonical(original)

    def test_order_events_in_the_file_are_skipped(self, tmp_path: Path) -> None:
        """Replaying a session means replaying its market data against a fresh engine.
        Feeding the old run's own output back in would double it."""
        mixed: list[Event] = [
            quote(1, "99", "101"),
            submit(2, "o1", OrderType.MARKET),
            trade(3, "100", 50),
        ]
        path = record(mixed, tmp_path / "mixed.jsonl")
        replayed = list(ReplaySource(path).stream())
        assert [type(e).__name__ for e in replayed] == ["MarketQuote", "MarketTrade"]

    def test_instruments_can_be_filtered(self, tmp_path: Path) -> None:
        path = record(
            [quote(1, "99", "101", instrument=AAPL), quote(2, "50", "51", instrument=MSFT)],
            tmp_path / "two.jsonl",
        )
        source = ReplaySource(path, instruments=frozenset({MSFT}))
        streamed = list(source.stream())
        assert len(streamed) == 1
        assert streamed[0].instrument_id == MSFT

    def test_streaming_twice_gives_the_same_events(self, tmp_path: Path) -> None:
        path = record(
            list(SyntheticFeed(instrument_id=AAPL, steps=20, seed=13).stream()),
            tmp_path / "f.jsonl",
        )
        source = ReplaySource(path)
        assert canonical(list(source.stream())) == canonical(list(source.stream()))

    def test_an_empty_recording_yields_nothing(self, tmp_path: Path) -> None:
        path = record([], tmp_path / "empty.jsonl")
        assert list(ReplaySource(path).stream()) == []

    def test_it_satisfies_the_protocol(self, tmp_path: Path) -> None:
        assert isinstance(ReplaySource(tmp_path / "x.jsonl"), MarketDataSource)

    def test_unknown_instruments_yield_nothing(self, tmp_path: Path) -> None:
        path = record([quote(1, "99", "101")], tmp_path / "f.jsonl")
        source = ReplaySource(path, instruments=frozenset({InstrumentId("NVDA")}))
        assert list(source.stream()) == []
