"""Rebuilding in-memory state from the journal.

Recovery is the claim the event-sourcing design is making, so it is worth being precise
about what it does and does not restore.

**Restored exactly:** ``EngineState`` (working orders, books, counters) and the
``Bookkeeper`` (ledger balances and positions). Both are pure functions of the event
sequence, so replaying the journal reproduces them byte for byte -- the property tests
assert this over random sessions.

**Not restored here:** the SQL read model. Those tables were written as the events were
originally processed and are still on disk. If the process died between journalling an
event and writing its projection, the read model is one step behind the journal until
the tables are rebuilt. The journal remains authoritative either way, which is the
whole point of writing it first; the gap is a stale query result, never a lost fill.
``rebuild_projections`` closes it by replaying into empty tables.

Replaying the whole journal, outputs included
---------------------------------------------
Both the commands and the engine's own output are fed back in. That works because each
consumer ignores what is not its own: ``EngineState.apply`` ignores ``OrderFilled`` (it
already accounted for that fill when the market event was applied), while the
``Bookkeeper`` ignores everything *except* fills and deposits. Feeding each of them the
whole stream is therefore simpler and safer than trying to route events by kind, and it
cannot drift out of step with the engine's own notion of which events matter.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence.bootstrap import clear_read_model
from tengine.persistence.projections import ProjectionBatch, ProjectionWriter
from tengine.persistence.session import session_scope

__all__ = ["RecoveryReport", "rebuild_projections", "recover"]


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """What replay found. Logged at startup so an empty journal is obvious."""

    events_replayed: int
    last_seq: int
    working_orders: int
    accounts: int

    @property
    def is_empty(self) -> bool:
        return self.events_replayed == 0


def recover(
    *,
    engine: EngineState,
    books: Bookkeeper,
    journal: EventJournal,
) -> RecoveryReport:
    """Replay the journal into a fresh engine and set of books."""
    replayed = 0
    last_seq = 0

    for record in journal.replay():
        engine.apply(record.event)
        books.apply(record.event)
        replayed += 1
        last_seq = record.seq

    return RecoveryReport(
        events_replayed=replayed,
        last_seq=last_seq,
        working_orders=len(engine.working_orders()),
        accounts=len(books.account_ids()),
    )


async def rebuild_projections(
    *,
    journal: EventJournal,
    session_factory: async_sessionmaker[AsyncSession],
) -> int:
    """Drop and rewrite the read model from the journal.

    The read-model tables are derived data, so the honest repair is to discard them and
    replay rather than to reconcile row by row. Reference tables (``users``,
    ``accounts``, ``instruments``) are left alone: those are *entered* by users, not
    derived from events, so they are authoritative in the database.
    """
    async with session_scope(session_factory) as session:
        await clear_read_model(session)

    engine = EngineState()
    books = Bookkeeper()
    written = 0

    async with session_scope(session_factory) as session:
        writer = ProjectionWriter(session)
        for record in journal.replay():
            produced = engine.apply(record.event)
            transactions = books.apply(record.event)
            transactions.extend(books.apply_all(produced))
            await writer.write(
                ProjectionBatch(
                    source=record.event,
                    produced=tuple(produced),
                    transactions=tuple(transactions),
                ),
                books,
            )
            written += 1

    return written
