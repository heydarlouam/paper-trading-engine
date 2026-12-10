"""The one internal market-data schema.

Every provider -- synthetic, Alpaca, Binance, or another venue -- is decoded by its
adapter and then passed through the runtime feed boundary. That boundary converts
provider underlying-unit sizes into standard lots. The engine never sees a vendor
payload or provider-specific size convention.

``MarketQuote`` and ``MarketTrade`` live in ``tengine.core.events`` rather than here,
because they are *events*: they flow through the journal, get sequence numbers, and are
replayed. Defining parallel non-event copies of them would mean two schemas to keep in
step and a conversion at every boundary. This module supplies the union alias the
engine matches on, plus ``Bar``, which is aggregate data rather than an event.

Quote versus trade
------------------
The distinction is load-bearing in the fill model, not cosmetic:

* A **quote** is an *offer* -- a price someone is willing to trade at. Market orders
  fill against it, because that is the price actually available.
* A **trade** is a *print* -- a transaction that happened. Resting limit orders fill
  against it, because a print through your price is evidence the market got there.

Filling market orders from trade prints is the single most common way a naive simulator
becomes optimistic, since a print carries no information about what is currently
offered. The fill model refuses to do it.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity

__all__ = ["Bar", "MarketEvent"]

type MarketEvent = MarketQuote | MarketTrade
"""Canonical engine event. Runtime feed events have sizes in standard lots.

Provider-reported underlying-unit sizes are converted once before entering the engine,
journal, market-data store, or replay. Persisted canonical events are already in lots.
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class Bar:
    """OHLCV aggregate over a fixed interval.

    Not an event: bars are derived data, written to and read from the columnar store
    (DuckDB, Phase 5) for charting and backtest warm-up. The fill engine never consumes
    a bar -- filling from OHLC is guesswork about the path within the interval, and the
    guess is always flattering.
    """

    instrument_id: InstrumentId
    start_ns: int
    end_ns: int
    open: Price
    high: Price
    low: Price
    close: Price
    volume: Quantity

    def __post_init__(self) -> None:
        if self.end_ns <= self.start_ns:
            raise ValueError(f"bar ends at {self.end_ns}, at or before its start {self.start_ns}")
        if self.high < self.low:
            raise ValueError(f"bar high {self.high} is below its low {self.low}")
        for name, value in (("open", self.open), ("close", self.close)):
            if not self.low <= value <= self.high:
                raise ValueError(f"bar {name} {value} is outside [{self.low}, {self.high}]")
        if self.volume.is_negative:
            raise ValueError(f"bar volume cannot be negative, got {self.volume}")
