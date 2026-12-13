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

from tengine.core.events import (
    HedgeModeActivated,
    InstrumentId,
    OrderAmended,
    OrderFilled,
    OrderRejected,
    OrderSubmitted,
)
from tengine.core.journal import EventJournal
from tengine.engine.fees import FeeModel
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence.bootstrap import clear_read_model
from tengine.persistence.projections import (
    ProjectionBatch,
    ProjectionWriter,
    read_read_model,
)
from tengine.persistence.session import session_scope

__all__ = [
    "ProjectionDrift",
    "RecoveryReport",
    "check_projections",
    "rebuild_projections",
    "recover",
]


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


@dataclass(frozen=True, slots=True)
class ProjectionDrift:
    """Where the SQL read model disagrees with the journal.

    Reported, never repaired: the fix is a rebuild, and a checker that also wrote would
    be a second writer with an opinion about what the journal meant.
    """

    journal_last_seq: int
    problems: tuple[str, ...]

    @property
    def consistent(self) -> bool:
        return not self.problems


async def check_projections(
    *,
    journal: EventJournal,
    session_factory: async_sessionmaker[AsyncSession],
    fee_model: FeeModel,
    multipliers: Mapping[InstrumentId, int],
) -> ProjectionDrift:
    """Compare the read model with what the journal says it should be.

    The journal is replayed into memory -- the same pure functions the live runtime
    uses -- and the result is compared with the tables. Nothing here writes, so it is
    safe to run while the process serves traffic, and it detects the two cases that
    matter: a projection that is *behind* the journal (a crash between the journal
    append and the projection commit) and one that is *wrong* (a hand-edited row, a
    failed partial batch from an older version).

    A healthy system reports no problems. A drift report is an instruction to rebuild,
    which is safe precisely because these tables are derived.
    """
    engine = EngineState(fee_model=fee_model)
    books = Bookkeeper(multipliers)

    expected_orders: dict[str, int | None] = {}
    order_quantity: dict[str, int] = {}
    expected_fills: dict[str, tuple[str, int, int]] = {}
    expected_entries: dict[str, tuple[str, int, int]] = {}
    last_seq = 0
    hedge_active = False

    for record in journal.replay():
        event = record.event
        produced = engine.apply(event)
        transactions = books.apply(event)
        transactions.extend(books.apply_all(produced))
        last_seq = record.seq

        if isinstance(event, HedgeModeActivated):
            hedge_active = True
        if isinstance(event, (OrderSubmitted, OrderAmended)):
            order_quantity[str(event.order_id)] = event.quantity.raw
        if isinstance(event, OrderSubmitted):
            rejected = any(
                isinstance(item, OrderRejected) and item.order_id == event.order_id
                for item in produced
            )
            if not rejected:
                expected_orders[str(event.order_id)] = None
        if isinstance(event, OrderFilled):
            expected_fills[str(event.fill_id)] = (
                str(event.account_id),
                event.quantity.raw,
                event.fees.raw,
            )
        for transaction in transactions:
            for index, entry in enumerate(transaction.entries):
                expected_entries[f"{transaction.txn_id}#{index}"] = (
                    str(transaction.account_id),
                    entry.debit.raw,
                    entry.credit.raw,
                )
        # Filled quantity is cumulative in the event, so the last fill for an order
        # gives the same number the live projection should have written.
        for item in produced:
            if isinstance(item, OrderFilled):
                quantity = order_quantity.get(str(item.order_id))
                if quantity is not None:
                    expected_orders[str(item.order_id)] = quantity - item.leaves_quantity.raw

    expected_positions: dict[tuple[str, str], tuple[int, int]] = {}
    expected_balances: dict[str, int] = {}
    for owned_account_id in sorted(books.account_ids()):
        expected_balances[str(owned_account_id)] = books.cash(owned_account_id).raw
        for position in books.portfolio.positions(owned_account_id, include_flat=True):
            expected_positions[(str(owned_account_id), str(position.instrument_id))] = (
                position.quantity.raw,
                position.cost_basis.raw,
            )

    problems: list[str] = []
    async with session_scope(session_factory) as session:
        rows = await read_read_model(session)

    orders = {row.id: row for row in rows.orders if hedge_active or row.id in expected_orders}
    fills = {row.id: row for row in rows.fills}
    entries = {row.id: row for row in rows.entries}
    positions = {(row.account_id, row.instrument_id): row for row in rows.positions}
    balances = {row.account_id: row for row in rows.balances}

    for order_id, expected_filled in expected_orders.items():
        order_row = orders.get(order_id)
        if order_row is None:
            problems.append(f"order {order_id} is in the journal and missing from the projection")
            continue
        if expected_filled is not None and order_row.filled_quantity.raw != expected_filled:
            problems.append(
                f"order {order_id} filled {order_row.filled_quantity.raw} but the journal implies "
                f"{expected_filled}"
            )
    for projected_order_id in orders:
        if projected_order_id not in expected_orders:
            problems.append(
                f"order {projected_order_id} is in the projection and not in the journal"
            )

    for fill_id, (fill_account, fill_quantity, fill_fees) in expected_fills.items():
        fill_row = fills.get(fill_id)
        if fill_row is None:
            problems.append(f"fill {fill_id} is in the journal and missing from the projection")
            continue
        if (fill_row.account_id, fill_row.quantity.raw, fill_row.fees.raw) != (
            fill_account,
            fill_quantity,
            fill_fees,
        ):
            problems.append(f"fill {fill_id} does not match the journal")
    for projected_fill_id in fills:
        if projected_fill_id not in expected_fills:
            problems.append(f"fill {projected_fill_id} is in the projection and not in the journal")

    for entry_id, (entry_account, debit, credit) in expected_entries.items():
        entry_row = entries.get(entry_id)
        if entry_row is None:
            problems.append(
                f"ledger entry {entry_id} is in the journal and missing from the projection"
            )
            continue
        if (entry_row.account_id, entry_row.debit.raw, entry_row.credit.raw) != (
            entry_account,
            debit,
            credit,
        ):
            problems.append(f"ledger entry {entry_id} does not match the journal")
    for projected_entry_id in entries:
        if projected_entry_id not in expected_entries:
            problems.append(
                f"ledger entry {projected_entry_id} is in the projection and not in the journal"
            )

    for (account_id, instrument_id), (quantity, cost_basis) in expected_positions.items():
        position_row = positions.get((account_id, instrument_id))
        if position_row is None:
            problems.append(f"position {account_id}/{instrument_id} is missing from the projection")
            continue
        if (position_row.quantity.raw, position_row.cost_basis.raw) != (quantity, cost_basis):
            problems.append(f"position {account_id}/{instrument_id} does not match the journal")

    for balance_account, cash in expected_balances.items():
        balance_row = balances.get(balance_account)
        if balance_row is None:
            problems.append(f"balance {balance_account} is missing from the projection")
            continue
        if balance_row.amount.raw != cash:
            problems.append(f"balance {balance_account} does not match the journal")

    return ProjectionDrift(journal_last_seq=last_seq, problems=tuple(sorted(problems)))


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
