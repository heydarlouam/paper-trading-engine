"""The market-data source interface.

Two protocols, because the two kinds of source are genuinely different shapes and
pretending otherwise helps nobody:

* ``MarketDataSource`` is **synchronous and finite** -- replayed history, generated
  data. It is a pull interface because the consumer sets the pace: a backtest wants to
  run as fast as the CPU allows, and a golden test wants to step one event at a time.
* ``LiveMarketDataSource`` (Phase 5) is **async and unbounded** -- a WebSocket that
  pushes when the venue feels like it, with reconnection and gap detection behind it.

Both yield the same canonical events, which is the property that matters: the engine
consumes one type regardless, so backtest and live share a code path with nothing
switching on which is which.

Determinism is a requirement of ``MarketDataSource``, not a nicety. Two iterations of
the same configured source must produce identical event sequences, because the golden
fill fixtures are recorded from one and compared against another.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Protocol, runtime_checkable

from tengine.marketdata.canonical import MarketEvent

__all__ = ["LiveMarketDataSource", "MarketDataSource"]


@runtime_checkable
class MarketDataSource(Protocol):
    """A finite, replayable, deterministic source of market events."""

    def stream(self) -> Iterator[MarketEvent]:
        """Yield events in non-decreasing timestamp order.

        Must be re-iterable: calling ``stream`` twice on the same source yields two
        identical sequences.
        """
        ...


@runtime_checkable
class LiveMarketDataSource(Protocol):
    """An unbounded source backed by a real venue. Implemented in Phase 5."""

    def stream(self) -> AsyncIterator[MarketEvent]:
        """Yield events until cancelled, reconnecting internally through failures.

        Declared ``def`` returning an ``AsyncIterator`` rather than ``async def``: an
        async generator function returns its iterator without being awaited, so the
        latter would describe a coroutine resolving to an iterator. (Phase 1 declared it
        the wrong way round; nothing implemented it until Phase 5, which is when the
        type checker got to see the mistake.)
        """
        ...
