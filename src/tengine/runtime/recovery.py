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
    AdminBalanceAdjusted,
    InstrumentId,
    OrderAccepted,
    OrderAmended,
    OrderCanceled,
    OrderExpired,
    OrderFilled,
    OrderRejected,
    OrderSubmitted,
)
from tengine.core.fixed import Money, Price, Quantity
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
    "expected_fill_position_id",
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
        # Recompute outputs from each durable input while replaying. The live writer
        # journals an input before applying it, then journals its outputs. A crash in
        # that narrow interval leaves the input durable but its output records absent.
        # Applying the deterministic outputs here closes that gap for the in-memory
        # books. When the recorded output rows are reached later, Bookkeeper's fill
        # idempotency guard makes them harmless duplicates.
        produced = engine.apply(record.event)
        books.apply(record.event)
        books.apply_all(produced)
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


@dataclass(frozen=True, slots=True)
class _ExpectedOrder:
    """One order row, as the journal says it must be.

    Built by replaying the journal only. Nothing is read from the ``orders`` table to
    decide what the ``orders`` table should contain -- that would make the check agree
    with any corruption it was supposed to find.
    """

    account_id: str
    instrument_id: str
    side: str
    order_type: str
    time_in_force: str
    status: str
    quantity: int
    filled_quantity: int
    limit_price: int | None
    stop_price: int | None
    position_id: str | None


_ORDER_FIELDS = (
    "account_id",
    "instrument_id",
    "side",
    "order_type",
    "time_in_force",
    "status",
    "quantity",
    "filled_quantity",
    "limit_price",
    "stop_price",
    "position_id",
)
_FILL_FIELDS = (
    "order_id",
    "account_id",
    "instrument_id",
    "side",
    "price",
    "quantity",
    "fees",
    "position_id",
)
_ENTRY_FIELDS = ("txn_id", "account_id", "account_type", "debit", "credit", "idempotency_key")
_ADMIN_FIELDS = ("account_id", "actor_user_id", "direction", "amount", "reason", "idempotency_key")
_POSITION_FIELDS = ("quantity", "cost_basis", "realized_pnl")
_HEDGE_FIELDS = ("account_id", "instrument_id", "quantity", "cost_basis", "realized_pnl")
_TERMINAL_STATUSES = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED"})


def expected_fill_position_id(
    event: OrderFilled, *, hedge_mode_active: bool
) -> tuple[str, str | None]:
    """The position key a fill row must hold, and a note when the event has no identity.

    ``OrderFilled.position_id`` is the identity the engine decided, so after the
    hedge-mode cutover it is used exactly as written: no account/instrument key and no
    order-ID fallback.

    Two shapes have no event identity to read:

    * A fill that happened before the cutover. The writer stored the legacy
      account/instrument key for those rows, and that is what the row must still say --
      the regenerated event is not the authority for pre-cutover history.
    * A post-cutover fill whose ``position_id`` is absent. ``OrderFilled`` allows it and
      the option-settlement producer emits it that way; the writer then uses the order
      ID as the leg key.

    In both cases the returned note says that the value is the writer's rule, not a
    value the journal stated, and callers put it in the drift message.
    """
    if not hedge_mode_active:
        return (
            f"legacy:{event.account_id}:{event.instrument_id}",
            "this fill predates the hedge-mode cutover, so the legacy "
            "account/instrument key is the writer's rule rather than the event's identity",
        )
    if event.position_id is not None:
        return str(event.position_id), None
    return (
        str(event.order_id),
        "the event carries no position_id, so the order ID is the writer's rule",
    )


def _value(enum_value: object) -> str:
    """The stored form of an enum column, or the value itself for a plain string."""
    return str(getattr(enum_value, "value", enum_value))


def _raw(value: Price | Quantity | Money | None) -> int | None:
    """The integer a fixed-point amount is stored as, or None."""
    return None if value is None else value.raw


def _compare(
    label: str,
    fields: tuple[str, ...],
    expected: tuple[object, ...],
    actual: tuple[object, ...],
    problems: list[str],
) -> None:
    """Report every field that disagrees, by name, rather than 'does not match'."""
    for name, wanted, found in zip(fields, expected, actual, strict=True):
        if wanted != found:
            problems.append(f"{label} {name} is {found!r} but the journal says {wanted!r}")


async def check_projections(
    *,
    journal: EventJournal,
    session_factory: async_sessionmaker[AsyncSession],
    fee_model: FeeModel,
    multipliers: Mapping[InstrumentId, int],
) -> ProjectionDrift:
    """Compare the read model with what the journal says it should be.

    The journal is replayed into memory -- the same pure functions the live runtime
    uses -- and the result is compared with every derived table: orders (identity, terms,
    status and target position), fills (amounts and position), ledger entries (amounts
    and idempotency key), netted positions, hedge positions, balances and admin
    adjustments (every column except the event timestamp).
    Each comparison reports the field that differs, so the answer names the corruption
    instead of announcing that one exists.

    Nothing here writes, so it is safe to run while the process serves traffic. A drift
    report is an instruction to rebuild, which is safe precisely because these tables are
    derived. A checker that repaired would be a second writer with its own opinion about
    what the journal meant.

    Fill position identity comes from ``OrderFilled.position_id`` when the event has
    one. A fill that carries none -- option settlement legs, and every fill written
    before the hedge-mode cutover -- has no journal identity to compare, so the checker
    reproduces the writer's rule and says so in the message.

    Two things are deliberately not checked: ``created_at_ns``, which is presentation
    rather than meaning, and the ordering of rows, which carries no information. And
    ``admin_adjustments`` is an append-only audit table rather than a cache -- a rebuild
    re-inserts a deleted row but refuses to overwrite a corrupted one, so that repair is
    manual.
    """
    engine = EngineState(fee_model=fee_model, multipliers=multipliers)
    books = Bookkeeper(multipliers)

    expected_orders: dict[str, dict[str, object]] = {}
    expected_fills: dict[str, tuple[object, ...]] = {}
    expected_entries: dict[str, tuple[object, ...]] = {}
    expected_adjustments: dict[str, tuple[object, ...]] = {}
    last_seq = 0

    def record_order(event: OrderSubmitted) -> None:
        expected_orders[str(event.order_id)] = {
            "account_id": str(event.account_id),
            "instrument_id": str(event.instrument_id),
            "side": _value(event.side),
            "order_type": _value(event.order_type),
            "time_in_force": _value(event.time_in_force),
            "status": "NEW",
            "quantity": event.quantity.raw,
            "filled_quantity": 0,
            "limit_price": _raw(event.limit_price),
            "stop_price": _raw(event.stop_price),
            "position_id": None if event.position_id is None else str(event.position_id),
        }

    def set_status(order_id: str, status: str) -> None:
        order = expected_orders.get(order_id)
        if order is None:
            return
        # Mirrors the writer: a fill that already advanced the row is not dragged back.
        if order["status"] in _TERMINAL_STATUSES and status == "PENDING":
            return
        order["status"] = status

    fill_identity_notes: dict[str, str] = {}

    def fill_position_id(event: OrderFilled) -> str:
        value, note = expected_fill_position_id(event, hedge_mode_active=books.hedge_mode_active)
        if note is not None:
            fill_identity_notes[str(event.fill_id)] = note
        return value

    def record_output(event: object) -> None:
        if isinstance(event, OrderAmended):
            order = expected_orders.get(str(event.order_id))
            if order is None:
                return
            order.update(
                quantity=event.quantity.raw,
                limit_price=_raw(event.limit_price),
                stop_price=_raw(event.stop_price),
                time_in_force=_value(event.time_in_force),
            )
        elif isinstance(event, OrderFilled):
            order = expected_orders.get(str(event.order_id))
            if order is not None:
                quantity = order["quantity"]
                assert isinstance(quantity, int)  # narrowed for the type checker
                order["filled_quantity"] = quantity - event.leaves_quantity.raw
                order["status"] = "FILLED" if event.leaves_quantity.is_zero else "PARTIALLY_FILLED"
            expected_fills[str(event.fill_id)] = (
                str(event.order_id),
                str(event.account_id),
                str(event.instrument_id),
                _value(event.side),
                event.price.raw,
                event.quantity.raw,
                event.fees.raw,
                fill_position_id(event),
            )
        elif isinstance(event, OrderAccepted):
            set_status(str(event.order_id), "PENDING")
        elif isinstance(event, OrderCanceled):
            set_status(str(event.order_id), "CANCELED")
        elif isinstance(event, OrderExpired):
            set_status(str(event.order_id), "EXPIRED")
        elif isinstance(event, OrderRejected):
            set_status(str(event.order_id), "REJECTED")

    for record in journal.replay():
        event = record.event
        produced = engine.apply(event)
        transactions = books.apply(event)
        transactions.extend(books.apply_all(produced))
        last_seq = record.seq

        if isinstance(event, AdminBalanceAdjusted):
            # Every column is a field of the event or of its transaction, so this table
            # is checkable in full. ``created_at_ns`` is the event timestamp.
            expected_adjustments[event.adjustment_id] = (
                str(event.account_id),
                event.actor_user_id,
                event.direction.value,
                event.amount.raw,
                event.reason,
                event.idempotency_key,
            )

        if isinstance(event, OrderSubmitted):
            rejected = any(
                isinstance(item, OrderRejected) and item.order_id == event.order_id
                for item in produced
            )
            if not rejected:
                record_order(event)
        record_output(event)
        for output in produced:
            record_output(output)

        for transaction in transactions:
            for index, entry in enumerate(transaction.entries):
                expected_entries[f"{transaction.txn_id}#{index}"] = (
                    transaction.txn_id,
                    str(transaction.account_id),
                    _value(entry.account),
                    entry.debit.raw,
                    entry.credit.raw,
                    f"{transaction.idempotency_key}#{index}",
                )

    orders: dict[str, _ExpectedOrder] = {
        order_id: _ExpectedOrder(**fields)  # type: ignore[arg-type]
        for order_id, fields in expected_orders.items()
    }

    expected_positions: dict[tuple[str, str], tuple[object, ...]] = {}
    expected_hedges: dict[str, tuple[object, ...]] = {}
    expected_balances: dict[tuple[str, str], int] = {}
    for owned_account_id in sorted(books.account_ids()):
        # Keyed by currency as well as account: the table is (account, currency), and
        # keying by account alone would silently drop an extra-currency row.
        expected_balances[(str(owned_account_id), "USD")] = books.cash(owned_account_id).raw
        for position in books.portfolio.positions(owned_account_id, include_flat=True):
            expected_positions[(str(owned_account_id), str(position.instrument_id))] = (
                position.quantity.raw,
                position.cost_basis.raw,
                position.realized_pnl.raw,
            )
        for hedge in books.hedge_positions(owned_account_id, include_closed=True):
            expected_hedges[str(hedge.position_id)] = (
                str(owned_account_id),
                str(hedge.position.instrument_id),
                hedge.position.quantity.raw,
                hedge.position.cost_basis.raw,
                hedge.position.realized_pnl.raw,
            )

    problems: list[str] = []
    async with session_scope(session_factory) as session:
        rows = await read_read_model(session)

    projected_orders = {row.id: row for row in rows.orders}
    projected_fills = {row.id: row for row in rows.fills}
    projected_entries = {row.id: row for row in rows.entries}
    projected_positions = {(row.account_id, row.instrument_id): row for row in rows.positions}
    projected_hedges = {row.position_id: row for row in rows.hedge_positions}
    projected_balances = {(row.account_id, row.currency): row for row in rows.balances}
    projected_adjustments = {row.id: row for row in rows.admin_adjustments}

    for order_id, order in orders.items():
        order_row = projected_orders.get(order_id)
        if order_row is None:
            problems.append(f"order {order_id} is in the journal and missing from the projection")
            continue
        _compare(
            f"order {order_id}",
            _ORDER_FIELDS,
            (
                order.account_id,
                order.instrument_id,
                order.side,
                order.order_type,
                order.time_in_force,
                order.status,
                order.quantity,
                order.filled_quantity,
                order.limit_price,
                order.stop_price,
                order.position_id,
            ),
            (
                order_row.account_id,
                order_row.instrument_id,
                _value(order_row.side),
                _value(order_row.order_type),
                _value(order_row.time_in_force),
                _value(order_row.status),
                order_row.quantity.raw,
                order_row.filled_quantity.raw,
                _raw(order_row.limit_price),
                _raw(order_row.stop_price),
                order_row.position_id,
            ),
            problems,
        )
    for projected_order_id in projected_orders:
        if projected_order_id not in orders:
            problems.append(
                f"order {projected_order_id} is in the projection and not in the journal"
            )

    for fill_id, expected_fill in expected_fills.items():
        fill_row = projected_fills.get(fill_id)
        if fill_row is None:
            problems.append(f"fill {fill_id} is in the journal and missing from the projection")
            continue
        note = fill_identity_notes.get(fill_id)
        label = f"fill {fill_id}" if note is None else f"fill {fill_id} ({note})"
        _compare(
            label,
            _FILL_FIELDS,
            expected_fill,
            (
                fill_row.order_id,
                fill_row.account_id,
                fill_row.instrument_id,
                _value(fill_row.side),
                fill_row.price.raw,
                fill_row.quantity.raw,
                fill_row.fees.raw,
                fill_row.position_id,
            ),
            problems,
        )
    for projected_fill_id in projected_fills:
        if projected_fill_id not in expected_fills:
            problems.append(f"fill {projected_fill_id} is in the projection and not in the journal")

    for entry_id, expected_entry in expected_entries.items():
        entry_row = projected_entries.get(entry_id)
        if entry_row is None:
            problems.append(
                f"ledger entry {entry_id} is in the journal and missing from the projection"
            )
            continue
        _compare(
            f"ledger entry {entry_id}",
            _ENTRY_FIELDS,
            expected_entry,
            (
                entry_row.txn_id,
                entry_row.account_id,
                entry_row.account_type,
                entry_row.debit.raw,
                entry_row.credit.raw,
                entry_row.idempotency_key,
            ),
            problems,
        )
    for projected_entry_id in projected_entries:
        if projected_entry_id not in expected_entries:
            problems.append(
                f"ledger entry {projected_entry_id} is in the projection and not in the journal"
            )

    for adjustment_id, expected_adjustment in expected_adjustments.items():
        adjustment_row = projected_adjustments.get(adjustment_id)
        if adjustment_row is None:
            problems.append(
                f"admin adjustment {adjustment_id} is in the journal "
                "and missing from the projection"
            )
            continue
        _compare(
            f"admin adjustment {adjustment_id}",
            _ADMIN_FIELDS,
            expected_adjustment,
            (
                adjustment_row.account_id,
                adjustment_row.actor_user_id,
                adjustment_row.direction,
                adjustment_row.amount.raw,
                adjustment_row.reason,
                adjustment_row.idempotency_key,
            ),
            problems,
        )
    for projected_adjustment_id in projected_adjustments:
        if projected_adjustment_id not in expected_adjustments:
            problems.append(
                f"admin adjustment {projected_adjustment_id} is in the projection "
                "and not in the journal"
            )

    for (account_id, instrument_id), expected_position in expected_positions.items():
        position_row = projected_positions.get((account_id, instrument_id))
        if position_row is None:
            problems.append(f"position {account_id}/{instrument_id} is missing from the projection")
            continue
        _compare(
            f"position {account_id}/{instrument_id}",
            _POSITION_FIELDS,
            expected_position,
            (position_row.quantity.raw, position_row.cost_basis.raw, position_row.realized_pnl.raw),
            problems,
        )
    for account_id, instrument_id in projected_positions:
        if (account_id, instrument_id) not in expected_positions:
            problems.append(
                f"position {account_id}/{instrument_id} is in the projection and not in the journal"
            )

    for position_id, expected_hedge in expected_hedges.items():
        hedge_row = projected_hedges.get(position_id)
        if hedge_row is None:
            problems.append(f"hedge position {position_id} is missing from the projection")
            continue
        _compare(
            f"hedge position {position_id}",
            _HEDGE_FIELDS,
            expected_hedge,
            (
                hedge_row.account_id,
                hedge_row.instrument_id,
                hedge_row.quantity.raw,
                hedge_row.cost_basis.raw,
                hedge_row.realized_pnl.raw,
            ),
            problems,
        )
    for projected_position_id in projected_hedges:
        if projected_position_id not in expected_hedges:
            problems.append(
                f"hedge position {projected_position_id} is in the projection "
                "and not in the journal"
            )

    for (balance_account, currency), cash in expected_balances.items():
        balance_row = projected_balances.get((balance_account, currency))
        if balance_row is None:
            problems.append(f"balance {balance_account}/{currency} is missing from the projection")
            continue
        if balance_row.amount.raw != cash:
            problems.append(
                f"balance {balance_account}/{currency} amount is {balance_row.amount.raw!r} "
                f"but the journal says {cash!r}"
            )
    for projected_balance_key in projected_balances:
        if projected_balance_key not in expected_balances:
            account_id, currency = projected_balance_key
            problems.append(
                f"balance {account_id}/{currency} is in the projection and not in the journal"
            )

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

    engine = EngineState(fee_model=fee_model, multipliers=multipliers)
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
