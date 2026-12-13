"""Perpetual reference prices keep Last, Index, and Mark semantics separate."""

from __future__ import annotations

import pytest

from tengine.core.events import InstrumentId
from tengine.core.fixed import Price
from tengine.marketdata.reference_prices import (
    IndexPriceObservation,
    IndexPricePolicy,
    MarkPricePolicy,
    index_price_from_sources,
    mark_price_from_index,
)

BTC = InstrumentId("BTCUSD")


def observation(source: str, price: str, ts_ns: int, instrument: InstrumentId = BTC):
    return IndexPriceObservation(
        instrument_id=instrument,
        source=source,
        price=Price.parse(price),
        ts_ns=ts_ns,
    )


class TestIndexPrice:
    def test_weighted_index_uses_configured_sources_and_weights(self) -> None:
        result = index_price_from_sources(
            (observation("venue-a", "100", 90), observation("venue-b", "110", 95)),
            instrument_id=BTC,
            policy=IndexPricePolicy(
                source_weights=(("venue-a", 1), ("venue-b", 3)),
                max_age_ns=20,
                min_sources=2,
            ),
            now_ns=100,
        )

        assert result is not None
        assert result.price == Price.parse("107.5")
        assert result.ts_ns == 90
        assert result.sources == ("venue-a", "venue-b")

    def test_stale_future_and_other_instrument_observations_do_not_contribute(self) -> None:
        result = index_price_from_sources(
            (
                observation("venue-a", "100", 70),
                observation("venue-b", "110", 101),
                observation("venue-c", "120", 99, InstrumentId("ETHUSD")),
            ),
            instrument_id=BTC,
            policy=IndexPricePolicy(
                source_weights=(("venue-a", 1), ("venue-b", 1)),
                max_age_ns=20,
            ),
            now_ns=100,
        )

        assert result is None

    def test_unknown_sources_are_ignored(self) -> None:
        result = index_price_from_sources(
            (observation("unconfigured", "999", 100),),
            instrument_id=BTC,
            policy=IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=10),
            now_ns=100,
        )

        assert result is None

    def test_duplicate_observation_for_a_configured_source_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="duplicate index observation"):
            index_price_from_sources(
                (observation("venue-a", "100", 100), observation("venue-a", "101", 100)),
                instrument_id=BTC,
                policy=IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=10),
                now_ns=100,
            )

    def test_policy_rejects_invalid_weights_and_freshness(self) -> None:
        with pytest.raises(ValueError, match="weights must be positive"):
            IndexPricePolicy(source_weights=(("venue-a", 0),), max_age_ns=10)
        with pytest.raises(ValueError, match="max_age_ns must be positive"):
            IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=0)


class TestMarkPrice:
    def test_mark_price_applies_configured_premium_to_index(self) -> None:
        index = index_price_from_sources(
            (observation("venue-a", "100", 100),),
            instrument_id=BTC,
            policy=IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=10),
            now_ns=100,
        )
        assert index is not None

        mark = mark_price_from_index(
            index,
            policy=MarkPricePolicy(premium_bps=25, max_index_age_ns=10),
            now_ns=105,
        )

        assert mark is not None
        assert mark.index_price == Price.parse("100")
        assert mark.price == Price.parse("100.25")
        assert mark.premium_bps == 25
        assert mark.ts_ns == 100

    def test_stale_or_missing_index_never_falls_back_to_last_or_entry_price(self) -> None:
        assert (
            mark_price_from_index(
                None,
                policy=MarkPricePolicy(max_index_age_ns=10),
                now_ns=100,
            )
            is None
        )

        index = index_price_from_sources(
            (observation("venue-a", "100", 80),),
            instrument_id=BTC,
            policy=IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=30),
            now_ns=80,
        )
        assert index is not None
        assert (
            mark_price_from_index(
                index,
                policy=MarkPricePolicy(max_index_age_ns=10),
                now_ns=100,
            )
            is None
        )

    def test_future_index_timestamp_is_not_used(self) -> None:
        index = index_price_from_sources(
            (observation("venue-a", "100", 101),),
            instrument_id=BTC,
            policy=IndexPricePolicy(source_weights=(("venue-a", 1),), max_age_ns=10),
            now_ns=101,
        )
        assert index is not None
        assert (
            mark_price_from_index(
                index,
                policy=MarkPricePolicy(max_index_age_ns=10),
                now_ns=100,
            )
            is None
        )

    def test_mark_policy_rejects_non_positive_result_configuration(self) -> None:
        with pytest.raises(ValueError, match="keep the resulting price positive"):
            MarkPricePolicy(premium_bps=-10_000)
