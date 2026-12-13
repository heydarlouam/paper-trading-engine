"""Knowing when the data stopped being true.

A feed does not usually fail loudly. It goes quiet -- the socket stays open, no error is
raised, and the last quote sits there looking exactly like a current one. Every valuation
downstream keeps using it, positions keep being marked, and margin keeps being assessed
against a price from twenty minutes ago.

That is the failure this module exists to make visible. It tracks when each instrument
was last heard from and classifies the answer, so the API can say "this price is 40
seconds old" rather than presenting it as fact.

Silence is not always staleness
-------------------------------
A thinly traded instrument at 3am is quiet because nothing is happening, not because
anything is broken. There is no way to tell those apart from the data alone, which is why
this reports *age* and a threshold rather than claiming to detect failure. The threshold
is per-feed: a Binance book updates many times a second, so ten seconds of silence is
suspicious; an illiquid US equity on IEX can legitimately go minutes between prints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Final

from tengine.core.events import InstrumentId, MarketQuote
from tengine.marketdata.canonical import MarketEvent

__all__ = ["Freshness", "StalenessTracker", "SymbolFreshness"]

_NANOS_PER_SECOND: Final = 1_000_000_000


class Freshness(Enum):
    """How much a price should be trusted."""

    FRESH = "FRESH"
    STALE = "STALE"
    NEVER_SEEN = "NEVER_SEEN"
    """No quote has ever arrived. Distinct from stale: there is nothing to be old."""


@dataclass(frozen=True, slots=True)
class SymbolFreshness:
    """One instrument's status, with the age that produced it."""

    instrument_id: InstrumentId
    state: Freshness
    age_ns: int
    last_seen_ns: int
    updates: int

    @property
    def age_seconds(self) -> float:
        """Age in seconds, for display. Time, not money -- a float is right here."""
        return self.age_ns / _NANOS_PER_SECOND

    @property
    def is_usable(self) -> bool:
        return self.state is Freshness.FRESH


@dataclass(slots=True)
class StalenessTracker:
    """Last-seen times per instrument, and the threshold that judges them."""

    threshold_ns: int = 30 * _NANOS_PER_SECOND
    """How long silence may last before a price is called stale.

    Thirty seconds is a compromise for a mixed equity and crypto universe. A per-feed
    value is the honest configuration -- see the module docstring.
    """

    last_seen: dict[InstrumentId, int] = field(default_factory=dict)
    updates: dict[InstrumentId, int] = field(default_factory=dict)

    def observe(self, event: MarketEvent) -> None:
        """Record the last executable quote; trade prints cannot refresh a CFD quote."""
        if not isinstance(event, MarketQuote):
            return
        instrument = event.instrument_id
        previous = self.last_seen.get(instrument, 0)
        # Never move the clock backwards: a late frame from a reconnected socket should
        # not make an instrument look fresher than the newest data actually seen.
        self.last_seen[instrument] = max(previous, event.ts_ns)
        self.updates[instrument] = self.updates.get(instrument, 0) + 1

    def freshness(self, instrument_id: InstrumentId, now_ns: int) -> SymbolFreshness:
        last = self.last_seen.get(instrument_id)
        if last is None:
            return SymbolFreshness(
                instrument_id=instrument_id,
                state=Freshness.NEVER_SEEN,
                age_ns=0,
                last_seen_ns=0,
                updates=0,
            )

        age = max(now_ns - last, 0)
        return SymbolFreshness(
            instrument_id=instrument_id,
            state=Freshness.FRESH if age <= self.threshold_ns else Freshness.STALE,
            age_ns=age,
            last_seen_ns=last,
            updates=self.updates.get(instrument_id, 0),
        )

    def report(self, now_ns: int) -> tuple[SymbolFreshness, ...]:
        """Every instrument seen so far, worst first.

        Worst first because the reason anyone opens this is to find what is broken, and
        a stale symbol at the bottom of an alphabetical list is a stale symbol nobody
        notices.
        """
        entries = [self.freshness(instrument, now_ns) for instrument in self.last_seen]
        return tuple(sorted(entries, key=lambda entry: (-entry.age_ns, entry.instrument_id)))

    def stale(self, now_ns: int) -> tuple[InstrumentId, ...]:
        return tuple(
            entry.instrument_id for entry in self.report(now_ns) if entry.state is Freshness.STALE
        )

    @property
    def tracked(self) -> int:
        return len(self.last_seen)
