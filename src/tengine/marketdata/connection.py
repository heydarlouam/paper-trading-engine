"""Staying connected to a venue that will disconnect you.

A live feed is not a stream you open once. Connections drop, venues restart, Binance
closes sockets after about a day by policy, and a laptop closes the lid. The question is
not whether the connection breaks but what happens when it does, and the answer has to
be automatic because nobody is watching at 3am.

The transport is a protocol
---------------------------
``Transport`` is the seam that makes any of this testable. The real implementation wraps
``websockets``; the tests use one that yields scripted frames and fails on cue. Without
that split, testing reconnection would mean either pointing CI at a live venue -- which
makes the suite fail when Binance has an outage, teaching everyone to ignore it -- or not
testing it at all, which is what usually happens.

Backoff is exponential and jittered
-----------------------------------
Exponential because a venue that just rejected you is not ready a millisecond later.
**Jittered** because it is not just this process reconnecting: an outage disconnects
everyone at once, and undelayed exponential backoff synchronises them into a thundering
herd that arrives together at 1s, 2s, 4s and knocks the venue over again as it recovers.
Full jitter -- a uniform draw from ``[0, delay]`` rather than the delay itself -- spreads
the retries out and is what AWS's architecture guidance recommends.

The random draw is the one place in this system where nondeterminism is deliberate.
Everything downstream of the adapter stays replayable because the *events* are journalled;
the retry schedule is not part of the data.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

__all__ = [
    "BackoffPolicy",
    "ConnectionStats",
    "Transport",
    "WebSocketTransport",
    "resilient_frames",
]

logger = logging.getLogger("tengine.marketdata")


@runtime_checkable
class Transport(Protocol):
    """One attempt at a connection: connect, yield frames, and stop.

    Deliberately minimal. Everything about *staying* connected -- retrying, backing off,
    counting failures -- lives in ``resilient_frames`` so that a transport implementation
    has nothing to get wrong beyond moving bytes.
    """

    def frames(self) -> AsyncIterator[str | bytes]:
        """Connect and yield frames until the connection ends or raises.

        Declared ``def`` returning an ``AsyncIterator``, not ``async def``. An async
        generator function is called *without* awaiting -- it returns the iterator
        directly -- so ``async def`` here would describe a coroutine that resolves to an
        iterator, which is a different and more awkward shape.
        """
        ...


@dataclass(frozen=True, slots=True)
class BackoffPolicy:
    """Exponential backoff with full jitter."""

    initial_seconds: float = 0.5
    maximum_seconds: float = 60.0
    multiplier: float = 2.0
    jitter: bool = True
    """Off only in tests that assert on exact delays. Never off in a deployment."""

    def __post_init__(self) -> None:
        if self.initial_seconds <= 0 or self.maximum_seconds <= 0:
            raise ValueError("backoff delays must be positive")
        if self.multiplier < 1:
            raise ValueError("a multiplier below 1 would shorten the delay on each failure")
        if self.maximum_seconds < self.initial_seconds:
            raise ValueError("the backoff ceiling must be at least the initial delay")

    def delay_for(self, attempt: int, rng: random.Random) -> float:
        """Delay before retry number ``attempt`` (1-based).

        Full jitter: a uniform draw from ``[0, ceiling]`` rather than the ceiling itself.
        Retrying at exactly 1s, 2s, 4s synchronises every client that was disconnected by
        the same outage into a herd that arrives together.
        """
        ceiling = min(
            self.initial_seconds * (self.multiplier ** max(attempt - 1, 0)),
            self.maximum_seconds,
        )
        return rng.uniform(0.0, ceiling) if self.jitter else ceiling


@dataclass(slots=True)
class ConnectionStats:
    """What the connection has been doing. Surfaced through the health endpoint."""

    connects: int = 0
    disconnects: int = 0
    frames: int = 0
    decode_errors: int = 0
    last_frame_ns: int = 0
    last_error: str = ""
    connected: bool = False

    def describe(self) -> str:
        return (
            f"{'connected' if self.connected else 'disconnected'}: "
            f"{self.frames} frames over {self.connects} connection(s), "
            f"{self.disconnects} drop(s), {self.decode_errors} bad frame(s)"
        )


@dataclass(slots=True)
class _Attempts:
    count: int = 0
    rng: random.Random = field(default_factory=random.Random)


async def resilient_frames(
    transport: Transport,
    *,
    backoff: BackoffPolicy | None = None,
    stats: ConnectionStats | None = None,
    max_attempts: int | None = None,
    rng: random.Random | None = None,
) -> AsyncIterator[str | bytes]:
    """Yield frames forever, reconnecting through failures.

    A clean end to the stream is treated exactly like an error: the venue closing a
    socket after 24 hours is not a reason to stop trading, it is a reason to reconnect.
    That is why the retry counter resets on any *successful frame* rather than on a
    successful connect -- a connection that opens and immediately dies is still failing,
    and should keep backing off rather than hammering at the initial delay.

    ``max_attempts`` exists for tests; a deployment leaves it None and retries forever.
    """
    policy = backoff or BackoffPolicy()
    counters = stats or ConnectionStats()
    attempts = _Attempts(rng=rng or random.Random())

    while True:
        try:
            counters.connects += 1
            counters.connected = True
            async for frame in transport.frames():
                counters.frames += 1
                # Reset only once data actually arrives. A socket that opens and dies is
                # still a failure, and should keep backing off.
                attempts.count = 0
                yield frame
            counters.last_error = "stream ended"
        except asyncio.CancelledError:
            counters.connected = False
            raise
        except Exception as error:
            # Every transport failure is retryable: a DNS blip, a TLS reset and a venue
            # restart are indistinguishable from here and all have the same answer.
            counters.last_error = f"{type(error).__name__}: {error}"
            logger.warning("market data connection failed: %s", counters.last_error)
        finally:
            counters.connected = False

        counters.disconnects += 1
        attempts.count += 1
        if max_attempts is not None and attempts.count > max_attempts:
            logger.error("giving up after %d attempts: %s", attempts.count, counters.last_error)
            return

        delay = policy.delay_for(attempts.count, attempts.rng)
        logger.info("reconnecting in %.2fs (attempt %d)", delay, attempts.count)
        # Cancellation propagates rather than being suppressed. Swallowing it here would
        # leave a task that cannot be shut down: the caller cancels, the sleep absorbs
        # it, and the loop reconnects instead of stopping.
        await asyncio.sleep(delay)


@dataclass(slots=True)
class WebSocketTransport:
    """The real transport, wrapping ``websockets``.

    Deliberately thin. Everything that could be got wrong -- retrying, backoff, counting
    failures -- lives in ``resilient_frames``; this only opens a socket, optionally sends
    a handshake, and yields what arrives. That is what makes the tested code path and the
    deployed one the same except for these twenty lines.

    ``websockets`` is imported inside the method rather than at module scope so that
    importing this module (which the tests do, for ``BackoffPolicy``) does not require
    the dependency to be installed or a network stack to exist.
    """

    url: str
    handshake: Sequence[str] = ()
    """Frames to send on connect, in order. Alpaca authenticates then subscribes."""

    open_timeout: float = 10.0
    ping_interval: float = 20.0
    """Keepalive. A silent socket behind a NAT is dropped without either side noticing,
    and a ping is how that turns into a reconnect rather than a permanently dead feed."""

    async def frames(self) -> AsyncIterator[str | bytes]:
        import websockets

        async with websockets.connect(
            self.url,
            open_timeout=self.open_timeout,
            ping_interval=self.ping_interval,
        ) as socket:
            for message in self.handshake:
                await socket.send(message)
            async for frame in socket:
                yield frame
