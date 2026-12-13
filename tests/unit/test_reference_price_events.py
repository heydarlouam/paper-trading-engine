"""Durable Index/Mark events remain deterministic and replayable."""

from __future__ import annotations

import pytest

from tengine.core.fixed import Price
from tengine.core.events import (
    IndexPriceUpdated,
    InstrumentId,
    MarkPriceUpdated,
    decode_event,
    encode_event,
)


BTC = InstrumentId("BTCUSD")


def test_index_price_event_round_trips_through_journal_codec() -> None:
    event = IndexPriceUpdated(
        ts_ns=123,
        instrument_id=BTC,
        price=Price.parse("100.25"),
        source_count=3,
    )

    assert decode_event(encode_event(event)) == event


def test_mark_price_event_round_trips_with_index_and_premium() -> None:
    event = MarkPriceUpdated(
        ts_ns=456,
        instrument_id=BTC,
        price=Price.parse("100.5"),
        index_price=Price.parse("100"),
        premium_bps=50,
    )

    assert decode_event(encode_event(event)) == event


@pytest.mark.parametrize("price", ["0", "-1"])
def test_index_price_event_rejects_non_positive_price(price: str) -> None:
    with pytest.raises(ValueError, match="index price must be positive"):
        IndexPriceUpdated(
            ts_ns=1,
            instrument_id=BTC,
            price=Price.parse(price),
            source_count=1,
        )


def test_index_price_event_requires_at_least_one_source() -> None:
    with pytest.raises(ValueError, match="source_count must be positive"):
        IndexPriceUpdated(
            ts_ns=1,
            instrument_id=BTC,
            price=Price.parse("100"),
            source_count=0,
        )


def test_mark_price_event_rejects_invalid_price_or_premium() -> None:
    with pytest.raises(ValueError, match="mark and index prices must be positive"):
        MarkPriceUpdated(
            ts_ns=1,
            instrument_id=BTC,
            price=Price.parse("0"),
            index_price=Price.parse("100"),
            premium_bps=0,
        )

    with pytest.raises(ValueError, match="mark premium must keep"):
        MarkPriceUpdated(
            ts_ns=1,
            instrument_id=BTC,
            price=Price.parse("100"),
            index_price=Price.parse("100"),
            premium_bps=-10_000,
        )
