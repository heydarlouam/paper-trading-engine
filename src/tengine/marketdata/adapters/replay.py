"""Replay recorded market data from a journal file.

The recorded format is the event journal's own JSONL -- not a second bespoke format.
That reuse is worth stating plainly, because it falls out of the design rather than
being engineered: the journal already stores canonically-encoded events with money as
decimal strings and no floats, so a recording *is* a journal and a journal *is* a
recording. Capturing a live session therefore produces a file that replays through the
engine unchanged, which is exactly what "reproduce this bug" needs to mean.

DuckDB (Phase 5) sits alongside this rather than replacing it: columnar storage is for
scanning millions of bars for charts and warm-up, while this is for replaying an exact
event sequence.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from tengine.core.events import Event, InstrumentId, MarketQuote, MarketTrade
from tengine.core.journal import EventJournal
from tengine.marketdata.canonical import MarketEvent

__all__ = ["ReplaySource", "record"]


@dataclass(frozen=True, slots=True)
class ReplaySource:
    """Streams canonical market events from the journal; sizes are already standard lots."""

    path: Path
    instruments: frozenset[InstrumentId] | None = None
    """Restrict to these instruments, or None for all of them."""

    def stream(self) -> Iterator[MarketEvent]:
        """Yield recorded market events in journal order.

        Order-lifecycle events in the same file are skipped: replaying a session's
        market data against a *fresh* engine is the useful operation, and feeding the
        old run's fills back in would double them.
        """
        with EventJournal(self.path) as journal:
            for record in journal.replay():
                event = record.event
                if not isinstance(event, MarketQuote | MarketTrade):
                    continue
                if self.instruments is not None and event.instrument_id not in self.instruments:
                    continue
                yield event


def record(events: Iterable[Event], path: Path | str) -> Path:
    """Write events to a journal file that ``ReplaySource`` can read back.

    Used to capture a synthetic feed into a fixture, so a golden test depends on a file
    on disk rather than on a generator whose parameters someone may later tune.
    """
    target = Path(path)
    with EventJournal(target) as journal:
        journal.append_all(list(events))
    return target
