"""Alpaca US equity market data.

Free tier realities, which shape the adapter rather than being footnotes to it:

* **IEX only.** IEX is a small share of US consolidated volume, so the book seen here is
  genuinely thinner than the real one. Fills simulated against it are optimistic about
  size and pessimistic about spread, and ``docs/data-caveats.md`` says so.
* **One concurrent connection.** Opening a second silently kills the first, so the
  adapter is written to be the only one, and the app holds a single instance.
* **Thirty symbols.** Enforced here rather than discovered at runtime, because the venue's
  refusal arrives as an error frame after the subscription is sent, which is a confusing
  place to learn about a limit.
* **US market hours.** From IST that is 19:00--01:30 local, which is why Binance is the
  feed to develop against and this one is the feed to demonstrate.

Authentication is a two-step handshake: connect, send credentials, wait for
``{"T": "success", "msg": "authenticated"}``, then subscribe. The adapter does not hold
keys itself -- they are passed in, so nothing here can accidentally log them.
"""

from __future__ import annotations

import json
import logging
import random
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Final

from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.connection import (
    BackoffPolicy,
    ConnectionStats,
    Transport,
    resilient_frames,
)
from tengine.marketdata.wire import WireError, decode_alpaca_frame

__all__ = ["ALPACA_IEX_URL", "MAX_FREE_SYMBOLS", "AlpacaFeed", "subscription_messages"]

logger = logging.getLogger("tengine.marketdata.alpaca")

ALPACA_IEX_URL: Final = "wss://stream.data.alpaca.markets/v2/iex"
MAX_FREE_SYMBOLS: Final = 30


def subscription_messages(symbols: Sequence[str], key: str, secret: str) -> tuple[str, str]:
    """The two frames the venue expects, in order: authenticate, then subscribe.

    Returned as data rather than sent here so they can be asserted on in a test without
    a socket, and so the credentials pass through one function that is easy to audit.
    """
    if not symbols:
        raise ValueError("at least one symbol is required")
    if len(symbols) > MAX_FREE_SYMBOLS:
        raise ValueError(
            f"the free tier allows {MAX_FREE_SYMBOLS} symbols for trades and quotes; "
            f"{len(symbols)} were requested. The venue rejects the excess after the "
            f"subscription is sent, which is a worse place to find out."
        )

    upper = [symbol.upper() for symbol in symbols]
    auth = json.dumps({"action": "auth", "key": key, "secret": secret})
    subscribe = json.dumps({"action": "subscribe", "trades": upper, "quotes": upper})
    return auth, subscribe


@dataclass(slots=True)
class AlpacaFeed:
    """Normalises the Alpaca v2 stream into canonical events."""

    transport: Transport
    backoff: BackoffPolicy = field(default_factory=BackoffPolicy)
    stats: ConnectionStats = field(default_factory=ConnectionStats)
    max_attempts: int | None = None
    rng: random.Random | None = None

    async def stream(self) -> AsyncIterator[MarketEvent]:
        """Yield events until cancelled, reconnecting through failures.

        Each frame is an *array* of messages, so one frame can produce several events --
        which is why this cannot share Binance's one-frame-one-event shape.
        """
        frames = resilient_frames(
            self.transport,
            backoff=self.backoff,
            stats=self.stats,
            max_attempts=self.max_attempts,
            rng=self.rng,
        )
        async for frame in frames:
            for event in self._decode(frame):
                self.stats.last_frame_ns = event.ts_ns
                yield event

    def _decode(self, frame: str | bytes) -> list[MarketEvent]:
        try:
            return decode_alpaca_frame(frame)
        except (WireError, ValueError, KeyError, TypeError) as error:
            self.stats.decode_errors += 1
            self.stats.last_error = f"{type(error).__name__}: {error}"
            logger.warning("dropping unreadable alpaca frame: %s", error)
            return []
