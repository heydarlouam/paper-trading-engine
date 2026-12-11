"""Choosing and normalising market-data sources.

Provider adapters emit sizes in underlying market units. This module is the single
boundary that converts those sizes to standard lots before events reach the engine,
journal, or market-data store. Persisted/replayed canonical events are already in
standard lots and must never be converted a second time.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace

from tengine.core.clock import Clock, LiveClock
from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Quantity
from tengine.core.volume import InstrumentVolumeSpec
from tengine.marketdata.adapters.alpaca import (
    ALPACA_IEX_URL,
    AlpacaFeed,
    subscription_messages,
)
from tengine.marketdata.adapters.binance import BinanceFeed, binance_stream_url
from tengine.marketdata.adapters.biquote import BiquoteFeed, BiquoteSignalRTransport
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.connection import ConnectionStats, WebSocketTransport
from tengine.runtime.feed import paced

__all__ = ["FeedSelection", "build_feed", "standard_lot_events"]

logger = logging.getLogger("tengine.marketdata")

_BINANCE_SYMBOLS = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}
_NON_EQUITY_SYMBOLS = frozenset({"BTCUSD", "ETHUSD", "UKOIL", "US30", "USOIL", "XAGUSD", "XAUUSD"})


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


async def standard_lot_events(
    events: AsyncIterator[MarketEvent],
    contract_sizes: Mapping[InstrumentId, int],
    *,
    aliases: Mapping[InstrumentId, InstrumentId] | None = None,
) -> AsyncIterator[MarketEvent]:
    """Convert provider underlying-unit sizes to standard lots exactly once.

    Contract sizes are loaded from active instrument reference data. Missing symbols
    fail closed rather than silently assuming a one-unit contract. The emitted events
    are the canonical persisted form consumed by matching and replay.
    """
    symbol_aliases = aliases or {}
    async for event in events:
        instrument_id = symbol_aliases.get(event.instrument_id, event.instrument_id)
        try:
            spec = InstrumentVolumeSpec(contract_sizes[instrument_id])
        except KeyError:
            raise ValueError(
                f"no active contract_size configured for market-data instrument {instrument_id}"
            ) from None

        if isinstance(event, MarketQuote):
            yield replace(
                event,
                instrument_id=instrument_id,
                bid_size=spec.market_units_to_lots(event.bid_size),
                ask_size=spec.market_units_to_lots(event.ask_size),
            )
        elif isinstance(event, MarketTrade):
            yield replace(
                event,
                instrument_id=instrument_id,
                size=spec.market_units_to_lots(event.size),
            )
        else:  # pragma: no cover - MarketEvent is a closed union
            raise TypeError(f"unsupported market event {type(event).__name__}")


async def _stamped_now(
    events: AsyncIterator[MarketEvent], clock: Clock
) -> AsyncIterator[MarketEvent]:
    """Re-stamp synthetic events with the wall clock, not the generator epoch."""
    async for event in events:
        yield replace(event, ts_ns=clock.now_ns())


def build_feed(
    name: str,
    symbols: Sequence[str],
    *,
    contract_sizes: Mapping[InstrumentId, int] | None = None,
    interval_seconds: float = 1.0,
    alpaca_key: str = "",
    alpaca_secret: str = "",
    clock: Clock | None = None,
) -> FeedSelection | None:
    """Build a feed whose output sizes are always standard lots."""
    if name == "none":
        return None
    if name not in ("synthetic", "binance", "alpaca", "biquote"):
        raise ValueError(f"unknown feed {name!r}")
    if not contract_sizes:
        raise ValueError("active instrument contract_sizes are required for an enabled market feed")

    if name == "synthetic":
        if not symbols:
            raise ValueError("synthetic feed needs at least one configured instrument")
        sources = [
            SyntheticFeed(
                instrument_id=InstrumentId(symbol),
                base_size=Quantity.from_int(contract_sizes[InstrumentId(symbol)]),
                steps=10_000,
                seed=index,
            )
            for index, symbol in enumerate(symbols)
        ]

        async def synthetic_stream() -> AsyncIterator[MarketEvent]:
            while True:
                for source in sources:
                    async for event in paced(source, interval_seconds=interval_seconds):
                        yield event

        stamped = _stamped_now(synthetic_stream(), clock if clock is not None else LiveClock())
        return FeedSelection(name, standard_lot_events(stamped, contract_sizes), symbols)

    if name == "binance":
        wanted = [provider for symbol, provider in _BINANCE_SYMBOLS.items() if symbol in symbols]
        if not wanted:
            raise ValueError("Binance feed supports only configured BTCUSD and ETHUSD instruments")
        aliases = {
            InstrumentId(provider): InstrumentId(symbol)
            for symbol, provider in _BINANCE_SYMBOLS.items()
            if symbol in symbols
        }
        stats = ConnectionStats()
        binance = BinanceFeed(
            transport=WebSocketTransport(url=binance_stream_url(wanted)), stats=stats
        )
        events = standard_lot_events(binance.stream(), contract_sizes, aliases=aliases)
        logger.info("binance feed for %s", ", ".join(wanted))
        canonical_symbols = [symbol for symbol in _BINANCE_SYMBOLS if symbol in symbols]
        return FeedSelection(name, events, canonical_symbols, stats)

    if name == "biquote":
        wanted = list(symbols)
        if not wanted:
            raise ValueError("biquote feed needs at least one configured instrument")
        stats = ConnectionStats()
        biquote = BiquoteFeed(
            transport=BiquoteSignalRTransport(symbols=wanted),
            stats=stats,
            clock=clock if clock is not None else LiveClock(),
        )
        events = standard_lot_events(biquote.stream(), contract_sizes)
        logger.info("biquote feed for %s", ", ".join(wanted))
        return FeedSelection(name, events, wanted, stats)

    if name == "alpaca":
        wanted = [symbol for symbol in symbols if symbol not in _NON_EQUITY_SYMBOLS]
        if not wanted:
            raise ValueError(
                "Alpaca IEX provides US equities, not the configured crypto, metal, "
                "oil, or index instruments"
            )
        stats = ConnectionStats()
        handshake = subscription_messages(wanted, alpaca_key, alpaca_secret)
        alpaca = AlpacaFeed(
            transport=WebSocketTransport(url=ALPACA_IEX_URL, handshake=handshake),
            stats=stats,
        )
        events = standard_lot_events(alpaca.stream(), contract_sizes)
        logger.info("alpaca IEX feed for %s", ", ".join(wanted))
        return FeedSelection(name, events, wanted, stats)

    raise ValueError(f"unknown feed {name!r}")  # pragma: no cover - Settings validates first
