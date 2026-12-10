"""Feed selection and canonical standard-lot normalization."""

from __future__ import annotations

import pytest

from tengine.core.clock import ManualClock
from tengine.core.events import InstrumentId
from tengine.core.fixed import Quantity
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.marketdata.canonical import MarketEvent
from tengine.runtime.feeds import build_feed

SYMBOLS = ("AAPL", "BTC-USD")
CONTRACT_SIZES = {
    InstrumentId("AAPL"): 1,
    InstrumentId("BTC-USD"): 1,
}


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
        with pytest.raises(ValueError, match="unknown"):
            build_feed("nasdaq", SYMBOLS)

    def test_synthetic_covers_every_configured_symbol(self) -> None:
        selection = build_feed(
            "synthetic", SYMBOLS, contract_sizes=CONTRACT_SIZES
        )
        assert selection is not None
        assert selection.name == "synthetic"
        assert selection.symbols == SYMBOLS

    def test_binance_provider_symbols_map_back_to_canonical_ids(self) -> None:
        symbols = ("BTCUSD", "ETHUSD", "UKOIL")
        sizes = {
            InstrumentId("BTCUSD"): 1,
            InstrumentId("ETHUSD"): 1,
            InstrumentId("UKOIL"): 1000,
        }
        selection = build_feed("binance", symbols, contract_sizes=sizes)
        assert selection is not None
        assert selection.symbols == ("BTCUSD", "ETHUSD")

    def test_enabled_feed_requires_reference_contract_sizes(self) -> None:
        with pytest.raises(ValueError, match="contract_sizes"):
            build_feed("synthetic", SYMBOLS)


class TestTheSyntheticFeedIsStampedNow:
    async def test_events_carry_the_wall_clock_rather_than_the_generator_sequence(
        self,
    ) -> None:
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        selection = build_feed(
            "synthetic",
            SYMBOLS,
            contract_sizes=CONTRACT_SIZES,
            interval_seconds=0.0,
            clock=clock,
        )
        assert selection is not None

        events = await take(selection.events, 3)
        assert [event.ts_ns for event in events] == [clock.now_ns()] * 3

    async def test_time_moves_forward_as_the_clock_does(self) -> None:
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        selection = build_feed(
            "synthetic",
            SYMBOLS,
            contract_sizes=CONTRACT_SIZES,
            interval_seconds=0.0,
            clock=clock,
        )
        assert selection is not None

        stamps: list[int] = []
        async for event in selection.events:
            stamps.append(event.ts_ns)
            clock.advance_by(1_000_000_000)
            if len(stamps) == 5:
                break

        assert stamps == sorted(stamps)
        assert len(set(stamps)) == 5

    async def test_the_first_symbol_price_path_is_untouched(self) -> None:
        clock = ManualClock(start_ns=1_700_000_000_000_000_000)
        selection = build_feed(
            "synthetic",
            SYMBOLS,
            contract_sizes=CONTRACT_SIZES,
            interval_seconds=0.0,
            clock=clock,
        )
        assert selection is not None

        raw = list(
            SyntheticFeed(
                instrument_id=InstrumentId("AAPL"),
                base_size=Quantity.from_int(1),
                steps=10_000,
                seed=0,
            ).stream()
        )[:4]
        seen = await take(selection.events, 4)

        assert [type(event) for event in seen] == [type(event) for event in raw]
        for produced, original in zip(seen, raw, strict=True):
            assert produced == type(original)(
                **{
                    **{field: getattr(original, field) for field in original.__slots__},
                    "ts_ns": clock.now_ns(),
                }
            )
