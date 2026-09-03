"""Choosing a market data source from configuration.

The one place that knows which venues exist. Everything downstream -- the pump, the
engine, the books -- receives an ``AsyncIterator[MarketEvent]`` and cannot tell a
Binance socket from a recorded journal, which is the Phase 5 acceptance criterion made
structural rather than aspirational.

Adding a venue means adding a branch here and an adapter beside the others. It does not
mean touching the engine, and that is the property worth protecting.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence

from tengine.core.events import InstrumentId
from tengine.marketdata.adapters.alpaca import ALPACA_IEX_URL, AlpacaFeed, subscription_messages
from tengine.marketdata.adapters.binance import BinanceFeed, binance_stream_url
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.connection import ConnectionStats, WebSocketTransport
from tengine.runtime.feed import repeating

__all__ = ["FeedSelection", "build_feed"]

logger = logging.getLogger("tengine.marketdata")


class FeedSelection:
    """The chosen stream, plus the connection stats it reports through."""

    __slots__ = ("events", "name", "stats", "symbols")

    def __init__(
        self,
        name: str,
        events: AsyncIterator[MarketEvent],
        symbols: Sequence[str],
        stats: ConnectionStats | None = None,
    ) -> None:
        self.name = name
        self.events = events
        self.symbols = tuple(symbols)
        self.stats = stats if stats is not None else ConnectionStats()


def _crypto(symbols: Sequence[str]) -> list[str]:
    """Symbols Binance can serve. ``BTC-USD`` here is ``BTCUSDT`` there."""
    return [symbol for symbol in symbols if symbol.endswith("-USD")]


def _equities(symbols: Sequence[str]) -> list[str]:
    return [symbol for symbol in symbols if not symbol.endswith("-USD")]


def build_feed(
    name: str,
    symbols: Sequence[str],
    *,
    interval_seconds: float = 1.0,
    alpaca_key: str = "",
    alpaca_secret: str = "",
) -> FeedSelection | None:
    """Build the configured feed, or None when no market is wanted."""
    if name == "none":
        return None

    if name == "synthetic":
        # Deterministic and always available -- the right demo feed, and the only one
        # that works with no network at all.
        source = SyntheticFeed(instrument_id=InstrumentId(symbols[0]), steps=10_000)
        return FeedSelection(
            name, repeating(source, interval_seconds=interval_seconds), symbols[:1]
        )

    if name == "binance":
        wanted = _crypto(symbols) or ["BTC-USD"]
        stats = ConnectionStats()
        binance = BinanceFeed(
            transport=WebSocketTransport(url=binance_stream_url(wanted)), stats=stats
        )
        logger.info("binance feed for %s", ", ".join(wanted))
        return FeedSelection(name, binance.stream(), wanted, stats)

    if name == "alpaca":
        wanted = _equities(symbols)
        stats = ConnectionStats()
        handshake = subscription_messages(wanted, alpaca_key, alpaca_secret)
        alpaca = AlpacaFeed(
            transport=WebSocketTransport(url=ALPACA_IEX_URL, handshake=handshake), stats=stats
        )
        logger.info("alpaca IEX feed for %s", ", ".join(wanted))
        return FeedSelection(name, alpaca.stream(), wanted, stats)

    raise ValueError(f"unknown feed {name!r}")  # pragma: no cover - Settings validates first
