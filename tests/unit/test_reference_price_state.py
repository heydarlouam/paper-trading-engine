"""EngineState keeps durable Index and Mark prices through replay and snapshots."""

from __future__ import annotations

import pytest

from tengine.core import events
from tengine.engine.state import EngineState

BTC = events.InstrumentId("BTCUSD")


def index_event(ts_ns: int, price: str = "100") -> events.IndexPriceUpdated:
    return events.IndexPriceUpdated(
        ts_ns=ts_ns,
        instrument_id=BTC,
        price=events.Price.parse(price),
        source_count=2,
    )


def mark_event(ts_ns: int, price: str = "100.25") -> events.MarkPriceUpdated:
    return events.MarkPriceUpdated(
        ts_ns=ts_ns,
        instrument_id=BTC,
        price=events.Price.parse(price),
        index_price=events.Price.parse("100"),
        premium_bps=25,
    )


def test_reference_price_events_update_engine_state() -> None:
    engine = EngineState()
    assert engine.apply(index_event(10)) == []
    assert engine.apply(mark_event(11)) == []
    assert engine.index_price(BTC) == index_event(10)
    assert engine.mark_price(BTC) == mark_event(11)


def test_older_reference_price_events_do_not_replace_newer_values() -> None:
    engine = EngineState()
    engine.apply(index_event(20, "102"))
    engine.apply(mark_event(20, "102.25"))
    assert engine.apply(index_event(19, "101")) == []
    assert engine.apply(mark_event(19, "101.25")) == []
    assert engine.index_price(BTC) == index_event(20, "102")
    assert engine.mark_price(BTC) == mark_event(20, "102.25")


def test_exact_reference_price_duplicates_are_idempotent() -> None:
    engine = EngineState()
    index = index_event(20)
    mark = mark_event(20)
    engine.apply(index)
    engine.apply(mark)
    assert engine.apply(index) == []
    assert engine.apply(mark) == []
    assert engine.index_price(BTC) == index
    assert engine.mark_price(BTC) == mark


def test_conflicting_reference_prices_at_same_timestamp_are_rejected() -> None:
    engine = EngineState()
    engine.apply(index_event(20, "100"))
    engine.apply(mark_event(20, "100.25"))
    with pytest.raises(ValueError, match="conflicting index price update"):
        engine.apply(index_event(20, "101"))
    with pytest.raises(ValueError, match="conflicting mark price update"):
        engine.apply(mark_event(20, "101.25"))


def test_reference_prices_round_trip_through_engine_snapshot() -> None:
    engine = EngineState()
    engine.apply(index_event(20, "100.5"))
    engine.apply(mark_event(21, "100.75"))
    snapshot = engine.to_snapshot()
    restored = EngineState()
    restored.restore(snapshot)
    assert restored.index_price(BTC) == engine.index_price(BTC)
    assert restored.mark_price(BTC) == engine.mark_price(BTC)
    assert restored.to_snapshot() == snapshot


def test_legacy_snapshot_without_reference_price_fields_restores() -> None:
    snapshot = EngineState().to_snapshot()
    snapshot.pop("index_prices")
    snapshot.pop("mark_prices")
    restored = EngineState()
    restored.restore(snapshot)
    assert restored.index_price(BTC) is None
    assert restored.mark_price(BTC) is None
