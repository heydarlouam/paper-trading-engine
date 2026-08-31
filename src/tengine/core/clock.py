"""Injectable clocks.

Every component that needs the time takes a ``Clock``. Nothing outside ``LiveClock``
may call ``time.time_ns()`` or ``datetime.now()``.

This is not ceremony: the golden fill tests and the journal-replay determinism test
both require that a given input sequence produces byte-identical output. A single
hidden wall-clock read anywhere in the engine destroys that property, and it destroys
it *intermittently*, which is the worst way to lose it.

Time is carried as **integer nanoseconds since the Unix epoch** throughout the system.
Datetimes are for display and API boundaries only -- they lose precision and drag
timezone handling into places that should not care.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "LiveClock", "ManualClock", "ns_to_datetime"]

NANOS_PER_SECOND = 1_000_000_000


def ns_to_datetime(timestamp_ns: int) -> datetime:
    """Convert epoch nanoseconds to an aware UTC datetime, for display boundaries."""
    return datetime.fromtimestamp(timestamp_ns / NANOS_PER_SECOND, tz=UTC)


@runtime_checkable
class Clock(Protocol):
    """Source of time. The only interface the rest of the system may depend on."""

    def now_ns(self) -> int:
        """Nanoseconds since the Unix epoch."""
        ...


class LiveClock:
    """Wall-clock time. The single place ``time`` is read in the whole system."""

    __slots__ = ()

    def now_ns(self) -> int:
        return time.time_ns()


class ManualClock:
    """Manually advanced clock, for deterministic tests and for historical replay.

    Named ``ManualClock`` rather than ``TestClock`` because replay depends on it just
    as much as tests do: feeding recorded market data through the engine means the
    engine's notion of "now" must follow the *data's* timestamps, not the machine's.
    That is what lets backtest and live share one code path.
    """

    __slots__ = ("_now_ns",)

    def __init__(self, start_ns: int = 0) -> None:
        if isinstance(start_ns, bool) or not isinstance(start_ns, int):
            raise TypeError(f"start_ns must be an int, got {type(start_ns).__name__}")
        self._now_ns = start_ns

    def now_ns(self) -> int:
        return self._now_ns

    def advance_to(self, timestamp_ns: int) -> None:
        """Jump forward to an absolute timestamp. Time never moves backwards."""
        if timestamp_ns < self._now_ns:
            raise ValueError(
                f"cannot move clock backwards: now={self._now_ns}, requested={timestamp_ns}"
            )
        self._now_ns = timestamp_ns

    def advance_by(self, delta_ns: int) -> None:
        if delta_ns < 0:
            raise ValueError(f"cannot advance by a negative duration: {delta_ns}")
        self._now_ns += delta_ns
