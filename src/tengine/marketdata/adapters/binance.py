"""Binance public market data.

The best free feed on the roadmap, and the one that makes this project testable from
IST: no account, no key, and **24/7**, so it is the only venue reachable at a reasonable
hour from India without waiting for the US session.

Combined streams
----------------
One socket carries every subscription -- ``/stream?streams=btcusdt@bookTicker/btcusdt@trade``
-- rather than one connection per symbol. That matters for the free tier: the rate limits
Binance publishes apply to REST, while a WebSocket carries hundreds of symbols with no
per-message quota. The scarce resource is historical backfill, not live streaming.

Timestamps
----------
The spot ``bookTicker`` stream carries no timestamp, only an order-book update id, so a
quote is stamped with **arrival time at this process**. Trades do carry an exchange
timestamp and use it. That inconsistency is the venue's, not a choice made here, and it
is disclosed because it means a Binance quote's ``ts_ns`` includes the IST-to-Singapore
network latency while a trade's does not.
"""

from __future__ import annotations

import logging
import random
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Final

from tengine.core.clock import Clock, LiveClock
from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.connection import (
    BackoffPolicy,
    ConnectionStats,
    Transport,
    resilient_frames,
)
from tengine.marketdata.wire import (
    WireError,
    decode_binance_book_ticker,
    decode_binance_trade,
    loads_exact,
)

__all__ = ["BinanceFeed", "binance_stream_url"]

logger = logging.getLogger("tengine.marketdata.binance")

BINANCE_WS_BASE: Final = "wss://stream.binance.com:9443"


def binance_stream_url(symbols: Sequence[str], *, base: str = BINANCE_WS_BASE) -> str:
    """Build a combined-stream URL for the given symbols.

    Binance wants lowercase symbols in the path and uppercases them in the payload,
    which is a small trap: subscribing to ``BTCUSDT@bookTicker`` silently yields nothing.
    """
    if not symbols:
        raise ValueError("at least one symbol is required")
    streams = "/".join(
        f"{symbol.lower().replace('-', '')}@{channel}"
        for symbol in symbols
        for channel in ("bookTicker", "trade")
    )
    return f"{base}/stream?streams={streams}"


@dataclass(slots=True)
class BinanceFeed:
    """Normalises the Binance combined stream into canonical events."""

    transport: Transport
    clock: Clock = field(default_factory=LiveClock)
    backoff: BackoffPolicy = field(default_factory=BackoffPolicy)
    stats: ConnectionStats = field(default_factory=ConnectionStats)
    max_attempts: int | None = None
    rng: random.Random | None = None

    async def stream(self) -> AsyncIterator[MarketEvent]:
        """Yield events until cancelled, reconnecting through failures."""
        frames = resilient_frames(
            self.transport,
            backoff=self.backoff,
            stats=self.stats,
            max_attempts=self.max_attempts,
            rng=self.rng,
        )
        async for frame in frames:
            event = self._decode(frame)
            if event is not None:
                self.stats.last_frame_ns = event.ts_ns
                yield event

    def _decode(self, frame: str | bytes) -> MarketEvent | None:
        """Route a frame by its stream name, counting anything unreadable.

        A malformed frame is counted and dropped rather than raised: one bad message
        must not take the feed down, but a silently ignored one is how a decoder bug
        goes unnoticed for a week, so the count is surfaced through the health endpoint.
        """
        try:
            envelope = loads_exact(frame)
            payload = envelope.get("data", envelope) if isinstance(envelope, dict) else None
            if not isinstance(payload, dict):
                raise WireError("frame is not an object")

            if payload.get("e") == "trade":
                return decode_binance_trade(frame)
            if "b" in payload and "a" in payload:
                return decode_binance_book_ticker(frame, ts_ns=self.clock.now_ns())

            # Subscription acknowledgements look like {"result": null, "id": 1}.
            return None
        except (WireError, ValueError, KeyError, TypeError) as error:
            self.stats.decode_errors += 1
            self.stats.last_error = f"{type(error).__name__}: {error}"
            logger.warning("dropping unreadable binance frame: %s", error)
            return None
