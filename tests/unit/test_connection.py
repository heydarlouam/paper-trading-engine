"""Reconnection, backoff, and staleness.

Every test drives a **fake transport**. That is the point of the ``Transport`` protocol:
testing reconnection against a real venue would mean the suite fails whenever Binance
has an outage, which teaches everyone to ignore red CI -- so the failures are scripted
instead, and they happen in microseconds.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Sequence

import pytest

from tengine.core.events import InstrumentId, MarketQuote
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.connection import (
    BackoffPolicy,
    ConnectionStats,
    Transport,
    resilient_frames,
)
from tengine.marketdata.staleness import Freshness, StalenessTracker

SECOND_NS = 1_000_000_000
AAPL = InstrumentId("AAPL")


class ScriptedTransport:
    """A transport that yields frames and fails exactly where told to.

    Each element of ``attempts`` is one connection: a list of frames to yield, or an
    exception to raise instead. Once exhausted it raises, which models a venue that
    stays down.
    """

    def __init__(self, attempts: Sequence[Sequence[str] | Exception]) -> None:
        self.attempts = list(attempts)
        self.connects = 0

    async def frames(self) -> AsyncIterator[str]:
        index = self.connects
        self.connects += 1

        if index >= len(self.attempts):
            raise ConnectionError("venue is still down")

        attempt = self.attempts[index]
        if isinstance(attempt, Exception):
            raise attempt
        for frame in attempt:
            yield frame


async def collect(stream: AsyncIterator[str], limit: int) -> list[str]:
    """Take at most ``limit`` frames, then close the generator."""
    out: list[str] = []
    async for frame in stream:
        out.append(frame)
        if len(out) >= limit:
            break
    await stream.aclose()
    return out


class TestBackoffPolicy:
    def test_delays_grow_exponentially(self) -> None:
        policy = BackoffPolicy(initial_seconds=1.0, multiplier=2.0, jitter=False)
        rng = random.Random(0)
        assert [policy.delay_for(n, rng) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]

    def test_the_ceiling_is_respected(self) -> None:
        policy = BackoffPolicy(initial_seconds=1.0, maximum_seconds=5.0, jitter=False)
        rng = random.Random(0)
        assert policy.delay_for(10, rng) == 5.0

    def test_jitter_spreads_retries_out(self) -> None:
        """An outage disconnects everyone at once. Without jitter they all reconnect at
        exactly 1s, 2s, 4s and knock the venue over again as it recovers."""
        policy = BackoffPolicy(initial_seconds=8.0, jitter=True)
        rng = random.Random(1234)
        draws = {policy.delay_for(1, rng) for _ in range(50)}
        assert len(draws) > 40, "jittered delays should almost never repeat"
        assert all(0.0 <= draw <= 8.0 for draw in draws), "full jitter stays within [0, ceiling]"

    def test_jitter_can_be_disabled_for_tests_only(self) -> None:
        policy = BackoffPolicy(initial_seconds=2.0, jitter=False)
        rng = random.Random(0)
        assert policy.delay_for(1, rng) == policy.delay_for(1, rng)

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"initial_seconds": 0}, "must be positive"),
            ({"multiplier": 0.5}, "shorten the delay"),
            ({"initial_seconds": 10.0, "maximum_seconds": 1.0}, "ceiling must be at least"),
        ],
    )
    def test_incoherent_policies_are_refused(self, kwargs: dict[str, float], match: str) -> None:
        with pytest.raises(ValueError, match=match):
            BackoffPolicy(**kwargs)


class TestReconnection:
    NO_WAIT = BackoffPolicy(initial_seconds=0.001, maximum_seconds=0.001, jitter=False)

    async def test_frames_flow_from_a_healthy_connection(self) -> None:
        transport = ScriptedTransport([["a", "b", "c"]])
        assert await collect(resilient_frames(transport, backoff=self.NO_WAIT), 3) == [
            "a",
            "b",
            "c",
        ]

    async def test_it_reconnects_after_a_failure(self) -> None:
        transport = ScriptedTransport([ConnectionError("reset"), ["after"]])
        assert await collect(resilient_frames(transport, backoff=self.NO_WAIT), 1) == ["after"]
        assert transport.connects == 2

    async def test_a_clean_stream_end_also_reconnects(self) -> None:
        """A venue closing a socket after 24 hours is not a reason to stop trading."""
        transport = ScriptedTransport([["first"], ["second"]])
        assert await collect(resilient_frames(transport, backoff=self.NO_WAIT), 2) == [
            "first",
            "second",
        ]

    async def test_it_keeps_trying_through_repeated_failures(self) -> None:
        transport = ScriptedTransport(
            [ConnectionError("1"), ConnectionError("2"), ConnectionError("3"), ["finally"]]
        )
        assert await collect(resilient_frames(transport, backoff=self.NO_WAIT), 1) == ["finally"]
        assert transport.connects == 4

    async def test_max_attempts_gives_up(self) -> None:
        """Only tests set this. A deployment retries forever."""
        transport = ScriptedTransport([ConnectionError("down")])
        frames = [
            frame
            async for frame in resilient_frames(transport, backoff=self.NO_WAIT, max_attempts=2)
        ]
        assert frames == []

    async def test_stats_record_what_happened(self) -> None:
        stats = ConnectionStats()
        transport = ScriptedTransport([ConnectionError("reset"), ["a", "b"]])
        await collect(resilient_frames(transport, backoff=self.NO_WAIT, stats=stats), 2)

        assert stats.frames == 2
        assert stats.connects == 2
        assert stats.disconnects >= 1
        assert "ConnectionError" in stats.last_error

    async def test_cancellation_is_not_swallowed(self) -> None:
        """Suppressing it in the backoff sleep would leave a task that cannot be shut
        down: the caller cancels, the sleep absorbs it, and the loop reconnects."""
        slow = BackoffPolicy(initial_seconds=30.0, jitter=False)
        transport = ScriptedTransport([ConnectionError("down")])

        async def run() -> None:
            async for _ in resilient_frames(transport, backoff=slow):
                pass

        task = asyncio.create_task(run())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_it_satisfies_the_transport_protocol(self) -> None:
        assert isinstance(ScriptedTransport([]), Transport)


class TestStaleness:
    def quote(self, ts_ns: int, instrument: InstrumentId = AAPL) -> MarketQuote:
        return MarketQuote(
            ts_ns=ts_ns,
            instrument_id=instrument,
            bid=Price.parse("100"),
            ask=Price.parse("101"),
            bid_size=Quantity.from_int(10),
            ask_size=Quantity.from_int(10),
        )

    def test_an_unseen_instrument_is_distinct_from_a_stale_one(self) -> None:
        """There is nothing to be old. Reporting it as stale would suggest a feed
        problem where there is simply no subscription."""
        tracker = StalenessTracker()
        assert tracker.freshness(AAPL, now_ns=SECOND_NS).state is Freshness.NEVER_SEEN

    def test_a_recent_quote_is_fresh(self) -> None:
        tracker = StalenessTracker(threshold_ns=30 * SECOND_NS)
        tracker.observe(self.quote(100 * SECOND_NS))
        assert tracker.freshness(AAPL, now_ns=110 * SECOND_NS).state is Freshness.FRESH

    def test_silence_past_the_threshold_is_stale(self) -> None:
        tracker = StalenessTracker(threshold_ns=30 * SECOND_NS)
        tracker.observe(self.quote(100 * SECOND_NS))
        assert tracker.freshness(AAPL, now_ns=200 * SECOND_NS).state is Freshness.STALE

    def test_the_age_is_reported_not_just_the_verdict(self) -> None:
        """The API says 'this price is 40 seconds old' rather than presenting it as fact."""
        tracker = StalenessTracker()
        tracker.observe(self.quote(100 * SECOND_NS))
        entry = tracker.freshness(AAPL, now_ns=140 * SECOND_NS)
        assert entry.age_ns == 40 * SECOND_NS
        assert entry.age_seconds == 40.0

    def test_the_clock_never_moves_backwards(self) -> None:
        """A late frame from a reconnected socket must not make an instrument look
        fresher than the newest data actually seen."""
        tracker = StalenessTracker()
        tracker.observe(self.quote(200 * SECOND_NS))
        tracker.observe(self.quote(100 * SECOND_NS))
        assert tracker.freshness(AAPL, now_ns=200 * SECOND_NS).last_seen_ns == 200 * SECOND_NS

    def test_updates_are_counted(self) -> None:
        tracker = StalenessTracker()
        for tick in range(3):
            tracker.observe(self.quote((100 + tick) * SECOND_NS))
        assert tracker.freshness(AAPL, now_ns=200 * SECOND_NS).updates == 3

    def test_the_report_puts_the_worst_first(self) -> None:
        """The reason anyone opens this is to find what is broken."""
        tracker = StalenessTracker(threshold_ns=SECOND_NS)
        tracker.observe(self.quote(100 * SECOND_NS, InstrumentId("FRESH")))
        tracker.observe(self.quote(10 * SECOND_NS, InstrumentId("ANCIENT")))

        report = tracker.report(now_ns=101 * SECOND_NS)
        assert str(report[0].instrument_id) == "ANCIENT"

    def test_stale_lists_only_the_stale(self) -> None:
        tracker = StalenessTracker(threshold_ns=SECOND_NS)
        tracker.observe(self.quote(100 * SECOND_NS, InstrumentId("FRESH")))
        tracker.observe(self.quote(10 * SECOND_NS, InstrumentId("ANCIENT")))
        assert tracker.stale(now_ns=101 * SECOND_NS) == (InstrumentId("ANCIENT"),)

    def test_a_future_timestamp_does_not_produce_a_negative_age(self) -> None:
        """Clock skew between a venue and this process is normal and must not underflow."""
        tracker = StalenessTracker()
        tracker.observe(self.quote(200 * SECOND_NS))
        assert tracker.freshness(AAPL, now_ns=100 * SECOND_NS).age_ns == 0
