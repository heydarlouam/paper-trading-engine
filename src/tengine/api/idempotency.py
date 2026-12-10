"""One lock per idempotency key, held for the whole request.

Two requests that carry the same key are one intent. They must not both run: the second
has to see the first one's result and replay it, or refuse because the payload differs.
The engine's queue serialises *submissions*, but the record mapping a key to its order is
written by the request after the submission, so those two steps need holding together.
This does that for one process.

A second process would need the same guarantee from the database. It still cannot place a
second close with the same key, because the order id is derived from the key and the
engine refuses duplicate ids, but it would answer 409 instead of replaying. That gap is
documented and untested, rather than papered over.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

__all__ = ["KeyedLocks"]


class KeyedLocks:
    """A lock per key, created on demand and dropped when nobody holds it."""

    __slots__ = ("_locks", "_waiters")

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, int] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._waiters[key] -= 1
            if self._waiters[key] == 0:
                # Dropping the entry keeps the map bounded by the requests in flight
                # rather than by every key the process has ever seen.
                self._waiters.pop(key, None)
                self._locks.pop(key, None)
