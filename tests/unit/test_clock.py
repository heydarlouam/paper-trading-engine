"""Clock injection. Determinism depends on nothing reading wall time behind our back."""

from __future__ import annotations

import time
from datetime import UTC

import pytest

from tengine.core.clock import Clock, LiveClock, ManualClock, ns_to_datetime


def test_both_clocks_satisfy_the_protocol() -> None:
    assert isinstance(LiveClock(), Clock)
    assert isinstance(ManualClock(), Clock)


class TestManualClock:
    def test_starts_where_told_and_does_not_drift(self) -> None:
        clock = ManualClock(start_ns=1_000)
        assert clock.now_ns() == 1_000
        assert clock.now_ns() == 1_000, "reading the time must not advance it"

    def test_advance_by(self) -> None:
        clock = ManualClock(start_ns=100)
        clock.advance_by(50)
        assert clock.now_ns() == 150

    def test_advance_to(self) -> None:
        clock = ManualClock()
        clock.advance_to(999)
        assert clock.now_ns() == 999

    def test_time_never_runs_backwards(self) -> None:
        # Replay feeds the clock from data timestamps; an out-of-order feed must be a
        # loud error, not a silently rewound clock.
        clock = ManualClock(start_ns=500)
        with pytest.raises(ValueError, match="backwards"):
            clock.advance_to(499)

    def test_negative_advance_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            ManualClock().advance_by(-1)

    def test_rejects_a_bool_start(self) -> None:
        with pytest.raises(TypeError):
            ManualClock(start_ns=True)  # type: ignore[arg-type]


class TestLiveClock:
    def test_returns_plausible_epoch_nanoseconds(self) -> None:
        before = time.time_ns()
        sampled = LiveClock().now_ns()
        after = time.time_ns()
        assert before <= sampled <= after

    def test_is_monotonic_enough_to_order_events(self) -> None:
        clock = LiveClock()
        assert clock.now_ns() <= clock.now_ns()


class TestConversion:
    def test_ns_to_datetime_is_utc_aware(self) -> None:
        moment = ns_to_datetime(1_700_000_000_000_000_000)
        assert moment.tzinfo is UTC
        assert moment.year == 2023

    def test_epoch(self) -> None:
        assert ns_to_datetime(0).isoformat() == "1970-01-01T00:00:00+00:00"
