"""biquote SignalR adapter: framing, decoding, and reconnect behaviour.

No network. The negotiate call and the WebSocket are never opened here; the framing and
the decoder are tested directly, and reconnect is tested through a scripted transport.
"""

from __future__ import annotations

import asyncio
import json
import random

from tengine.core.events import InstrumentId, MarketQuote
from tengine.marketdata.adapters.biquote import (
    RECORD_SEPARATOR,
    BiquoteFeed,
    BiquoteSignalRTransport,
    handshake_message,
    signalr_split,
    subscribe_message,
)
from tengine.marketdata.connection import BackoffPolicy, ConnectionStats

SEVEN = ["BTCUSD", "ETHUSD", "UKOIL", "US30", "USOIL", "XAGUSD", "XAUUSD"]


def tick_message(symbol: str = "XAUUSD", bid: str = "4396.10", ask: str = "4396.40") -> str:
    envelope = {
        "type": 1,
        "target": "ReceiveTick",
        "arguments": [
            {
                "symbol": symbol,
                "bid": bid,
                "ask": ask,
                "mid": "4396.25",
                "timestamp": "2026-12-11T10:00:00Z",
            }
        ],
    }
    return json.dumps(envelope) + RECORD_SEPARATOR


def feed_for(symbols: list[str] = SEVEN) -> BiquoteFeed:
    return BiquoteFeed(transport=BiquoteSignalRTransport(symbols=symbols))


def test_handshake_and_subscribe_are_record_separated() -> None:
    assert handshake_message() == '{"protocol": "json", "version": 1}' + RECORD_SEPARATOR
    frame = json.loads(subscribe_message(["EURUSD", "XAUUSD"]).rstrip(RECORD_SEPARATOR))
    assert frame == {
        "type": 1,
        "invocationId": "1",
        "target": "Subscribe",
        "arguments": [["EURUSD", "XAUUSD"]],
    }


def test_one_frame_can_carry_several_messages() -> None:
    raw = "{}" + RECORD_SEPARATOR + tick_message() + tick_message("BTCUSD")
    parts = signalr_split(raw)
    assert len(parts) == 3
    assert parts[0] == "{}"


def test_tick_becomes_a_quote_in_standard_units_pending_conversion() -> None:
    event = feed_for()._decode(tick_message("XAUUSD", "4396.10", "4396.40"))
    assert isinstance(event, MarketQuote)
    assert event.instrument_id == InstrumentId("XAUUSD")
    assert str(event.bid) == "4396.1"
    assert str(event.ask) == "4396.4"
    assert event.bid_size == event.ask_size
    assert event.ts_ns > 0


def test_handshake_ping_and_other_invocations_are_ignored_without_counting_errors() -> None:
    feed = feed_for()
    assert feed._decode("{}") is None
    assert feed._decode(json.dumps({"type": 6}) + RECORD_SEPARATOR) is None
    assert feed._decode(json.dumps({"type": 1, "target": "SomethingElse", "arguments": []})) is None
    assert feed.stats.decode_errors == 0


def test_unsubscribed_symbols_are_dropped_silently() -> None:
    feed = feed_for(["XAUUSD"])
    assert feed._decode(tick_message("EURUSD")) is None
    assert feed.stats.decode_errors == 0


def test_crossed_book_is_counted_as_a_decode_error_not_a_quote() -> None:
    feed = feed_for()
    assert feed._decode(tick_message("XAUUSD", bid="4396.50", ask="4396.40")) is None
    assert feed.stats.decode_errors == 1


def test_malformed_tick_is_counted_and_dropped() -> None:
    feed = feed_for()
    bad = json.dumps({"type": 1, "target": "ReceiveTick", "arguments": [{"symbol": "XAUUSD"}]})
    assert feed._decode(bad) is None
    assert feed.stats.decode_errors == 1


class ScriptedTransport:
    """Fails the first attempt, then serves ticks, to exercise the reconnect path."""

    def __init__(self, symbols: list[str]) -> None:
        self.symbols = symbols
        self.attempts = 0

    def frames(self):  # type: ignore[no-untyped-def]
        self.attempts += 1
        return self._run(self.attempts)

    async def _run(self, attempt: int):  # type: ignore[no-untyped-def]
        if attempt == 1:
            raise ConnectionError("simulated outage")
            yield  # pragma: no cover - makes this an async generator
        yield tick_message("XAUUSD", "4396.10", "4396.40")
        yield tick_message("BTCUSD", "100.00", "100.10")


def test_reconnects_after_a_failure_and_keeps_streaming() -> None:
    transport = ScriptedTransport(["XAUUSD", "BTCUSD"])
    stats = ConnectionStats()
    feed = BiquoteFeed(
        transport=transport,  # type: ignore[arg-type]
        stats=stats,
        backoff=BackoffPolicy(initial_seconds=0.001, maximum_seconds=0.002, jitter=False),
        max_attempts=3,
        rng=random.Random(0),
    )

    async def collect() -> list[str]:
        seen: list[str] = []
        async for event in feed.stream():
            seen.append(str(event.instrument_id))
            if len(seen) == 2:
                break
        return seen

    assert asyncio.run(asyncio.wait_for(collect(), timeout=5)) == ["XAUUSD", "BTCUSD"]
    assert transport.attempts == 2
