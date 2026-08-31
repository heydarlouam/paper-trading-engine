"""In-process event bus.

The PDF suggested NATS / Redis Streams / Redpanda. All three are real distributed
brokers whose value shows up when producers and consumers are separate processes.
This system is one process, so a broker would add operational weight, a second failure
mode, and nondeterminism in tests while buying nothing.

What a broker would genuinely have given us is *durability*, and that comes from the
append-only journal (``tengine.core.journal``) instead -- which is the stronger
property anyway, since it survives a broker outage and doubles as the audit trail.

The ``Bus`` protocol exists so that swapping in NATS later is one adapter class rather
than a refactor. That is the actual content of the claim "a modular monolith that
could be split into services".

Delivery is **ordered and awaited**: subscribers receive events in subscription order,
one at a time. That is deliberate -- concurrent fan-out would make the order of side
effects nondeterministic, and determinism is the whole point of the design.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterable
from typing import Protocol, runtime_checkable

from tengine.core.events import Event

__all__ = ["Bus", "InProcessBus", "Subscription"]

EventHandler = Callable[[Event], Awaitable[None]]


class Subscription:
    """Handle returned by ``subscribe``. Cancel it to stop receiving events."""

    __slots__ = ("_active", "_bus", "handler", "types")

    def __init__(
        self,
        bus: InProcessBus,
        handler: EventHandler,
        types: frozenset[type[Event]] | None,
    ) -> None:
        self._bus = bus
        self.handler = handler
        self.types = types
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def matches(self, event: Event) -> bool:
        return self.types is None or type(event) in self.types

    def cancel(self) -> None:
        if self._active:
            self._active = False
            self._bus._remove(self)


@runtime_checkable
class Bus(Protocol):
    """The seam a real message broker would slot into."""

    async def publish(self, event: Event) -> None: ...

    def subscribe(
        self,
        handler: EventHandler,
        types: Iterable[type[Event]] | None = None,
    ) -> Subscription: ...


class InProcessBus:
    """Ordered, awaited, in-memory pub/sub."""

    __slots__ = ("_subscriptions",)

    def __init__(self) -> None:
        self._subscriptions: list[Subscription] = []

    def subscribe(
        self,
        handler: EventHandler,
        types: Iterable[type[Event]] | None = None,
    ) -> Subscription:
        """Register ``handler``. Pass ``types`` to filter, or ``None`` for everything."""
        subscription = Subscription(
            self,
            handler,
            frozenset(types) if types is not None else None,
        )
        self._subscriptions.append(subscription)
        return subscription

    def _remove(self, subscription: Subscription) -> None:
        # cancel() guards against double removal, so a miss here is not an error.
        with contextlib.suppress(ValueError):
            self._subscriptions.remove(subscription)

    async def publish(self, event: Event) -> None:
        """Deliver to every matching subscriber, in order.

        A failing subscriber does not rob the others of the event: all handlers run,
        then the failures are raised together. Silently swallowing a handler error in
        a trading system is how a fill goes unrecorded.
        """
        # Snapshot first: a handler is allowed to subscribe or cancel during delivery.
        targets = [sub for sub in tuple(self._subscriptions) if sub.active and sub.matches(event)]

        errors: list[Exception] = []
        for subscription in targets:
            try:
                await subscription.handler(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append(exc)

        if errors:
            raise ExceptionGroup(
                f"{len(errors)} subscriber(s) failed on {type(event).__name__}", errors
            )

    def queue(
        self,
        types: Iterable[type[Event]] | None = None,
        maxsize: int = 0,
    ) -> tuple[asyncio.Queue[Event], Subscription]:
        """Bridge the bus to an ``asyncio.Queue``.

        This is how the engine boundary task consumes events: it owns a queue, drains
        it, and calls the synchronous engine core. See ``docs/architecture.md`` on the
        sync/async boundary.
        """
        target: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)

        async def _enqueue(event: Event) -> None:
            await target.put(event)

        return target, self.subscribe(_enqueue, types)
