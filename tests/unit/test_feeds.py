"""Choosing a feed, and the one stream that has to be re-stamped.

``build_feed`` is a small function, but the synthetic branch carries a correction that
is easy to lose in a refactor and whose symptom appears nowhere near the code: a chart
plotting today's prices in 1970, and a staleness indicator that cries wolf about the
demo's own feed until nobody reads it.
"""

from __future__ import annotations

import pytest

from tengine.core.clock import ManualClock
from tengine.core.events import InstrumentId
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.marketdata.canonical import MarketEvent
from tengine.runtime.feeds import build_feed

SYMBOLS = ("AAPL", "BTC-USD")


async def take(events: object, count: int) -> list[MarketEvent]:
    collected: list[MarketEvent] = []
    async for event in events:  # type: ignore[attr-defined]
        collected.append(event)
        if len(collected) == count:
            break
    return collected


class TestSelection:
    def test_none_means_no_market(self) -> None:
        assert build_feed("none", SYMBOLS) is None

    def test_an_unknown_name_is_refused(self) -> None:
        """Silently falling back to no feed would look like a market that never moved."""
        with pytest.raises(ValueError, match="unknown"):
            build_feed("nasdaq", SYMBOLS)

    def test_synthetic_takes_the_first_symbol(self) -> None:
        selection = build_feed("synthetic", SYMBOLS)
        assert selection is not None
        assert selection.name == "synthetic"
        assert selection.symbols == ("AAPL",)


class TestTheSyntheticFeedIsStampedNow:
    async def test_events_carry_the_wall_clock_rather_than_the_generator_sequence(
        self,
    ) -> None:
        """``SyntheticFeed`` numbers from ``start_ns``, which is zero so the golden
        fixtures do not depend on when the suite ran. Left alone, that stamps a live
        demo's quotes at the 1970 epoch."""
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        selection = build_feed("synthetic", SYMBOLS, interval_seconds=0.0, clock=clock)
        assert selection is not None

        events = await take(selection.events, 3)
        assert [event.ts_ns for event in events] == [clock.now_ns()] * 3

    async def test_time_moves_forward_as_the_clock_does(self) -> None:
        """``repeating`` loops the generator forever, so a timestamp derived from the
        generator's own step would restart in the past on every loop. Reading the clock
        at emission is what makes the stream monotonic across those loops."""
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        selection = build_feed("synthetic", SYMBOLS, interval_seconds=0.0, clock=clock)
        assert selection is not None

        stamps: list[int] = []
        async for event in selection.events:
            stamps.append(event.ts_ns)
            clock.advance_by(1_000_000_000)
            if len(stamps) == 5:
                break

        assert stamps == sorted(stamps)
        assert len(set(stamps)) == 5

    async def test_the_price_path_is_untouched(self) -> None:
        """Only the timestamp is replaced. Re-stamping must not become a licence to
        adjust anything a fill would be computed from."""
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        stamped = build_feed("synthetic", SYMBOLS, interval_seconds=0.0, clock=clock)
        assert stamped is not None

        raw = list(SyntheticFeed(instrument_id=InstrumentId("AAPL"), steps=10_000).stream())[:4]
        seen = await take(stamped.events, 4)

        assert [type(event) for event in seen] == [type(event) for event in raw]
        for produced, original in zip(seen, raw, strict=True):
            assert produced == type(original)(
                **{
                    **{field: getattr(original, field) for field in original.__slots__},
                    "ts_ns": clock.now_ns(),
                }
            )
