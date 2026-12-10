"""Rebuilding in-memory state from the journal.

Recovery is the claim the event-sourcing design is making, so it is worth being precise
about what it does and does not restore.

**Restored exactly:** ``EngineState`` (working orders, books, counters) and the
``Bookkeeper`` (ledger balances and positions). Both are pure functions of the event
sequence, so replaying the journal reproduces them byte for byte.

**Not restored here:** the SQL read model. Those tables were written as the events were
originally processed and are still on disk. If the process died between journalling an
event and writing its projection, the read model is one step behind the journal until
the tables are rebuilt. The journal remains authoritative either way.
``rebuild_projections`` closes that gap by replaying into empty tables.

Replaying the whole journal, outputs included
---------------------------------------------
Both the commands and the engine's own output are fed back in. That works because each
consumer ignores what is not its own: ``EngineState.apply`` ignores ``OrderFilled``
(it already accounted for that fill when the market event was applied), while the
``Bookkeeper`` ignores everything except fills and deposits. Feeding each consumer
the whole stream is simpler and safer than routing events by kind.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tengine.core.events import AccountId, Event, InstrumentId
from tengine.core.journal import EventJournal
from tengine.engine.fees import FeeModel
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
    fee_model: FeeModel,
    multipliers: Mapping[InstrumentId, int],
) -> int:
    """Rebuild SQL read models using the same execution and contract configuration.

    These arguments are deliberately required: silently falling back to zero fees or
    unit contract multipliers would produce a plausible but financially incorrect
    projection. Callers must supply the same configuration used by the live runtime.
    """
    async with session_scope(session_factory) as session:
        await clear_read_model(session)

    engine = EngineState(fee_model=fee_model)
    books = Bookkeeper(multipliers)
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
