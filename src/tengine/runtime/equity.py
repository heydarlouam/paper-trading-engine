"""Recording the equity curve that performance metrics are computed from.

Metrics need a time series; the books only know *now*. Something has to sample, and this
is it: the margin sweep already values every account on its heartbeat, so the sample is
taken there rather than by a second timer doing the same work.

Two bounds, both deliberate
---------------------------
Sampling at the heartbeat's 500 ms would be 172,800 points per account per day, for a
statistic computed over daily returns. ``min_interval_ns`` throttles to one point a
minute by default, and ``capacity`` caps the history at a fixed number of points so a
long-running process cannot grow without limit. Losing the oldest samples degrades the
metrics gently -- a shorter window -- rather than exhausting memory, which does not.

Not persisted, and rebuildable
------------------------------
The curve lives in memory and a restart empties it. That is a real gap and it is worth
naming: the leaderboard is briefly thin after a deploy. It is acceptable because the
curve is *derived* -- ``rebuild_from_journal`` reconstructs it by replaying the events
that produced it, in the same way every other projection in this system is rebuilt. A
table would make it durable at the cost of a migration and a second write on every
sweep, which is not a trade worth making for a figure that is already an approximation.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from typing import Final

from tengine.core.events import AccountId, Event, MarketQuote
from tengine.core.fixed import Money
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.portfolio.metrics import EquityPoint
from tengine.runtime.marks import marks_for

__all__ = ["EquityRecorder", "rebuild_from_journal"]

_ONE_MINUTE_NS: Final = 60 * 1_000_000_000
_DEFAULT_CAPACITY: Final = 10_000


class EquityRecorder:
    """A bounded, throttled equity curve per account."""

    __slots__ = ("_curves", "_last", "capacity", "min_interval_ns")

    def __init__(
        self,
        *,
        min_interval_ns: int = _ONE_MINUTE_NS,
        capacity: int = _DEFAULT_CAPACITY,
    ) -> None:
        self.min_interval_ns = min_interval_ns
        self.capacity = capacity
        self._curves: dict[AccountId, deque[EquityPoint]] = {}
        self._last: dict[AccountId, int] = {}

    def record(self, account_id: AccountId, ts_ns: int, equity: Money) -> bool:
        """Append a point unless one was taken too recently. Returns whether it was kept."""
        previous = self._last.get(account_id)
        if previous is not None and ts_ns - previous < self.min_interval_ns:
            return False

        curve = self._curves.get(account_id)
        if curve is None:
            curve = deque(maxlen=self.capacity)
            self._curves[account_id] = curve

        curve.append(EquityPoint(ts_ns=ts_ns, equity=equity))
        self._last[account_id] = ts_ns
        return True

    def curve(self, account_id: AccountId) -> Sequence[EquityPoint]:
        return tuple(self._curves.get(account_id, ()))

    def account_ids(self) -> tuple[AccountId, ...]:
        return tuple(sorted(self._curves))

    def __len__(self) -> int:
        return sum(len(curve) for curve in self._curves.values())


def rebuild_from_journal(
    events: Iterable[Event],
    *,
    min_interval_ns: int = _ONE_MINUTE_NS,
    capacity: int = _DEFAULT_CAPACITY,
) -> EquityRecorder:
    """Reconstruct the curve by replaying events, as any other projection is rebuilt.

    Equity is resampled whenever a quote arrives, because a quote is the only thing that
    changes an account's value without the account doing anything. Fills change it too,
    but a fill is always accompanied by the quote that caused it.
    """
    engine = EngineState()
    books = Bookkeeper()
    recorder = EquityRecorder(min_interval_ns=min_interval_ns, capacity=capacity)

    for event in events:
        produced = engine.apply(event)
        books.apply(event)
        books.apply_all(produced)

        if not isinstance(event, MarketQuote):
            continue
        for account_id in books.account_ids():
            marks = marks_for(engine, books, account_id)
            recorder.record(account_id, event.ts_ns, books.equity(account_id, marks))

    return recorder
