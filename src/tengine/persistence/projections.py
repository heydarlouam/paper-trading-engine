"""Writing engine output to the query-side tables.

The journal is the source of truth for engine state; these tables are a **read model**.
Nothing here is authoritative, and that is what makes the whole design safe: if a
projection is wrong, deleting the tables and replaying the journal rebuilds them. If the
journal were wrong there would be nothing to fall back to, which is why it is written
first and separately.

This is the one component that legitimately writes across accounts, because it is
applying the engine's own output rather than serving a user. Its session is explicitly
marked unscoped, and it lives inside ``persistence`` so the tenancy guard can say that
every cross-account write is in one place.

Ordering
--------
Rows are written in dependency order -- orders before fills, ledger entries before the
balance cache they summarise -- because foreign keys are enforced. The caches
(``positions``, ``balances``) are written last and are copied wholesale from the
``Bookkeeper``, which already holds the correct values; recomputing them here would
mean two implementations of the same arithmetic, and eventually two answers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.core.events import (
    AccountId,
    AdminBalanceAdjusted,
    Event,
    FundsDeposited,
    FundsWithdrawn,
    HedgeModeActivated,
    OrderAccepted,
    OrderAmended,
    OrderAmendRequested,
    OrderCanceled,
    OrderExpired,
    OrderFilled,
    OrderRejected,
    OrderStatus,
    OrderSubmitted,
)
from tengine.core.fixed import Quantity
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.ledger.entries import Transaction
from tengine.persistence import models
from tengine.tenancy.scoping import mark_unscoped

__all__ = ["ProjectedRows", "ProjectionBatch", "ProjectionWriter", "read_read_model"]


@dataclass(frozen=True, slots=True)
class ProjectionBatch:
    """One engine step: the command that arrived and everything it caused.

    The source event is carried alongside the output because the outputs are
    deliberately thin -- ``OrderAccepted`` names an order but does not repeat its terms.
    Writing the ``orders`` row needs both.
    """

    source: Event
    produced: Sequence[Event] = ()
    transactions: Sequence[Transaction] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class ProjectedRows:
    """Every row of the derived tables, as read for a consistency check."""

    orders: tuple[models.Order, ...]
    fills: tuple[models.Fill, ...]
    entries: tuple[models.LedgerEntry, ...]
    positions: tuple[models.Position, ...]
    hedge_positions: tuple[models.HedgePositionRecord, ...]
    balances: tuple[models.Balance, ...]
    admin_adjustments: tuple[models.AdminAdjustment, ...]


async def read_read_model(session: AsyncSession) -> ProjectedRows:
    """Read the whole read model, unscoped.

    Lives beside the writer rather than in the caller: the persistence package is the
    only place allowed to run an unscoped query, and an architecture test enforces
    that. A checker that reached into the tables from ``runtime`` would be outside that
    boundary even though it only reads.
    """
    mark_unscoped(session)
    return ProjectedRows(
        orders=tuple((await session.execute(select(models.Order))).scalars().all()),
        fills=tuple((await session.execute(select(models.Fill))).scalars().all()),
        entries=tuple((await session.execute(select(models.LedgerEntry))).scalars().all()),
        positions=tuple((await session.execute(select(models.Position))).scalars().all()),
        hedge_positions=tuple(
            (await session.execute(select(models.HedgePositionRecord))).scalars().all()
        ),
        balances=tuple((await session.execute(select(models.Balance))).scalars().all()),
        admin_adjustments=tuple(
            (await session.execute(select(models.AdminAdjustment))).scalars().all()
        ),
    )


class ProjectionWriter:
    """Applies engine output to the read-model tables. Internal; never serves a request."""

    __slots__ = ("_hedge_mode_active", "_session")

    def __init__(self, session: AsyncSession) -> None:
        mark_unscoped(session)
        self._session = session
        self._hedge_mode_active = False

    async def write(self, batch: ProjectionBatch, books: Bookkeeper) -> None:
        touched: set[AccountId] = set()
        self._hedge_mode_active = books.hedge_mode_active

        if isinstance(batch.source, HedgeModeActivated):
            touched.update(books.account_ids())

        if isinstance(batch.source, AdminBalanceAdjusted):
            await self._insert_admin_adjustment(batch.source)
            touched.add(batch.source.account_id)

        if isinstance(batch.source, FundsWithdrawn):
            await self._approve_withdrawal_request(batch.source)
            touched.add(batch.source.account_id)

        if isinstance(batch.source, FundsDeposited) and batch.source.request_id is not None:
            await self._approve_deposit_request(batch.source)
            touched.add(batch.source.account_id)

        if isinstance(batch.source, OrderAmendRequested):
            amended = next(
                (
                    event
                    for event in batch.produced
                    if isinstance(event, OrderAmended) and event.order_id == batch.source.order_id
                ),
                None,
            )
            if amended is not None:
                await self._amend_order(amended)
                touched.add(amended.account_id)

        if isinstance(batch.source, OrderSubmitted):
            rejected = any(
                isinstance(event, OrderRejected) and event.order_id == batch.source.order_id
                for event in batch.produced
            )
            # Rejected orders are deliberately not written to `orders`. They are
            # malformed by definition -- a LIMIT order with no limit price is exactly
            # what the CHECK constraints exist to keep out of the table -- and the
            # audit trail does not depend on this table: the journal holds both the
            # submission and the rejection with its reason, and the caller is told
            # immediately in the 422. Recording invalid rows to a table whose
            # constraints describe *valid* orders would mean weakening the constraints
            # to accommodate data nobody queries.
            if not rejected:
                await self._insert_order(batch.source)
                touched.add(batch.source.account_id)

        for event in batch.produced:
            account = getattr(event, "account_id", None)
            if isinstance(account, str):
                touched.add(AccountId(account))

            if isinstance(event, OrderFilled):
                await self._insert_fill(event)
                await self._advance_order(event)
            elif isinstance(event, OrderAccepted):
                await self._set_status(event.order_id, OrderStatus.PENDING, event.ts_ns)
            elif isinstance(event, OrderCanceled):
                await self._set_status(event.order_id, OrderStatus.CANCELED, event.ts_ns)
            elif isinstance(event, OrderExpired):
                await self._set_status(event.order_id, OrderStatus.EXPIRED, event.ts_ns)

            elif isinstance(event, OrderRejected):
                await self._set_status(event.order_id, OrderStatus.REJECTED, event.ts_ns)

        for transaction in batch.transactions:
            await self._insert_entries(transaction)
            touched.add(transaction.account_id)

        for account_id in sorted(touched):
            await self._sync_caches(account_id, books, batch.source.ts_ns)

        await self._session.flush()

    # ---- orders and fills ---------------------------------------------------

    async def _insert_order(self, event: OrderSubmitted) -> None:
        # Replay may present an event whose row already exists: a rebuild that keeps
        # the table, a retried batch, or a restart that replays before the projection
        # pointer is known to be current. Identity fields must agree; mutable order
        # terms are legitimately different after an amendment, so they are not compared
        # here and are corrected by the events that follow.
        existing = await self._session.get(models.Order, str(event.order_id))
        if existing is not None:
            if (
                existing.account_id != str(event.account_id)
                or existing.instrument_id != str(event.instrument_id)
                or existing.side != event.side
                or existing.created_at_ns != event.ts_ns
            ):
                raise ValueError("order projection conflicts with an existing row")
            return
        self._session.add(
            models.Order(
                id=str(event.order_id),
                account_id=str(event.account_id),
                instrument_id=str(event.instrument_id),
                side=event.side,
                order_type=event.order_type,
                time_in_force=event.time_in_force,
                status=OrderStatus.NEW,
                quantity=event.quantity,
                filled_quantity=Quantity.zero(),
                limit_price=event.limit_price,
                stop_price=event.stop_price,
                position_id=None if event.position_id is None else str(event.position_id),
                created_at_ns=event.ts_ns,
                updated_at_ns=event.ts_ns,
            )
        )
        await self._session.flush()

    async def _amend_order(self, event: OrderAmended) -> None:
        order = await self._session.get(models.Order, str(event.order_id))
        if order is None:
            raise ValueError("amended order is missing from the read model")
        if order.status.is_terminal:
            raise ValueError("terminal orders cannot be amended")
        if event.quantity < order.filled_quantity:
            raise ValueError("amended quantity is below the persisted filled quantity")
        order.quantity = event.quantity
        order.limit_price = event.limit_price
        order.stop_price = event.stop_price
        order.time_in_force = event.time_in_force
        order.updated_at_ns = event.ts_ns

    async def _insert_fill(self, event: OrderFilled) -> None:
        existing = await self._session.get(models.Fill, str(event.fill_id))
        if existing is not None:
            if (
                existing.order_id != str(event.order_id)
                or existing.account_id != str(event.account_id)
                or existing.instrument_id != str(event.instrument_id)
                or existing.price != event.price
                or existing.quantity != event.quantity
                or existing.fees != event.fees
            ):
                raise ValueError("fill projection conflicts with an existing row")
            return
        self._session.add(
            models.Fill(
                id=str(event.fill_id),
                order_id=str(event.order_id),
                account_id=str(event.account_id),
                instrument_id=str(event.instrument_id),
                side=event.side,
                price=event.price,
                quantity=event.quantity,
                fees=event.fees,
                position_id=(
                    f"legacy:{event.account_id}:{event.instrument_id}"
                    if not self._hedge_mode_active
                    else str(event.position_id or event.order_id)
                ),
                executed_at_ns=event.ts_ns,
            )
        )

    async def _advance_order(self, event: OrderFilled) -> None:
        order = await self._session.get(models.Order, str(event.order_id))
        if order is None:  # pragma: no cover - defensive
            return
        # Absolute, not incremental. The event carries the quantity *remaining* after
        # this fill, so it is cumulative truth: replaying the same fill twice must not
        # double-count, and a rebuilt projection must reach the same number as the live
        # one because both are computed from the same event field.
        filled_from_event = order.quantity - event.leaves_quantity
        if filled_from_event > order.filled_quantity:
            order.filled_quantity = filled_from_event
        order.status = (
            OrderStatus.FILLED if event.leaves_quantity.is_zero else OrderStatus.PARTIALLY_FILLED
        )
        order.updated_at_ns = event.ts_ns

    async def _set_status(self, order_id: str, status: OrderStatus, ts_ns: int) -> None:
        order = await self._session.get(models.Order, str(order_id))
        if order is None:  # pragma: no cover - defensive
            return
        # A fill that arrived in the same batch already advanced this order; an
        # acceptance must not drag it back to PENDING.
        if order.status.is_terminal and status is OrderStatus.PENDING:
            return
        order.status = status
        order.updated_at_ns = ts_ns

    async def _approve_deposit_request(self, event: FundsDeposited) -> None:
        if event.request_id is None:
            return
        row = await self._session.get(models.DepositRequest, event.request_id)
        if row is None:
            return
        if (
            row.account_id != str(event.account_id)
            or row.amount != event.amount
            or row.id != event.request_id
        ):
            raise ValueError("deposit event does not match its durable request")
        row.status = "APPROVED"
        row.decision_by = event.actor_user_id
        row.decision_reason = event.approval_reason
        row.updated_at_ns = event.ts_ns

    async def _approve_withdrawal_request(self, event: FundsWithdrawn) -> None:
        row = await self._session.get(models.WithdrawalRequest, event.withdrawal_id)
        if row is None:
            return
        if (
            row.account_id != str(event.account_id)
            or row.amount != event.amount
            or row.idempotency_key != event.idempotency_key
        ):
            raise ValueError("withdrawal event does not match its durable request")
        row.status = "APPROVED"
        row.decision_by = event.actor_user_id
        row.decision_reason = event.reason
        row.updated_at_ns = event.ts_ns

    async def _insert_admin_adjustment(self, event: AdminBalanceAdjusted) -> None:
        existing = await self._session.get(models.AdminAdjustment, event.adjustment_id)
        if existing is not None:
            if (
                existing.account_id != str(event.account_id)
                or existing.actor_user_id != event.actor_user_id
                or existing.direction != event.direction.value
                or existing.amount != event.amount
                or existing.reason != event.reason
                or existing.idempotency_key != event.idempotency_key
            ):
                raise ValueError("idempotency key reused with different adjustment data")
            return
        self._session.add(
            models.AdminAdjustment(
                id=event.adjustment_id,
                account_id=str(event.account_id),
                actor_user_id=event.actor_user_id,
                direction=event.direction.value,
                amount=event.amount,
                reason=event.reason,
                idempotency_key=event.idempotency_key,
                created_at_ns=event.ts_ns,
            )
        )

    # ---- ledger -------------------------------------------------------------

    async def _insert_entries(self, transaction: Transaction) -> None:
        for index, entry in enumerate(transaction.entries):
            entry_id = f"{transaction.txn_id}#{index}"
            existing = await self._session.get(models.LedgerEntry, entry_id)
            if existing is not None:
                if (
                    existing.txn_id != transaction.txn_id
                    or existing.account_id != str(transaction.account_id)
                    or existing.account_type != entry.account.value
                    or existing.debit != entry.debit
                    or existing.credit != entry.credit
                    or existing.idempotency_key != f"{transaction.idempotency_key}#{index}"
                ):
                    raise ValueError("ledger projection conflicts with an existing posting")
                continue
            self._session.add(
                models.LedgerEntry(
                    id=entry_id,
                    txn_id=transaction.txn_id,
                    account_id=str(transaction.account_id),
                    account_type=entry.account.value,
                    debit=entry.debit,
                    credit=entry.credit,
                    idempotency_key=f"{transaction.idempotency_key}#{index}",
                    created_at_ns=transaction.ts_ns,
                )
            )

    # ---- caches -------------------------------------------------------------

    async def _sync_caches(self, account_id: AccountId, books: Bookkeeper, ts_ns: int) -> None:
        """Copy positions and balances from the in-memory books.

        Wholesale rather than incrementally, and copied rather than recomputed: the
        ``Bookkeeper`` already holds the right numbers, and a second implementation of
        the same arithmetic here would eventually disagree with the first.
        """
        for position in books.portfolio.positions(account_id, include_flat=True):
            key = (str(account_id), str(position.instrument_id))
            row = await self._session.get(models.Position, key)
            if row is None:
                self._session.add(
                    models.Position(
                        account_id=str(account_id),
                        instrument_id=str(position.instrument_id),
                        quantity=position.quantity,
                        cost_basis=position.cost_basis,
                        realized_pnl=position.realized_pnl,
                        updated_at_ns=ts_ns,
                    )
                )
            else:
                row.quantity = position.quantity
                row.cost_basis = position.cost_basis
                row.realized_pnl = position.realized_pnl
                row.updated_at_ns = ts_ns

        for hedge_position in books.hedge_positions(account_id, include_closed=True):
            position = hedge_position.position
            hedge_row = await self._session.get(
                models.HedgePositionRecord, str(hedge_position.position_id)
            )
            if hedge_row is None:
                self._session.add(
                    models.HedgePositionRecord(
                        position_id=str(hedge_position.position_id),
                        account_id=str(account_id),
                        instrument_id=str(position.instrument_id),
                        quantity=position.quantity,
                        cost_basis=position.cost_basis,
                        realized_pnl=position.realized_pnl,
                        updated_at_ns=ts_ns,
                    )
                )
            else:
                if hedge_row.account_id != str(account_id) or hedge_row.instrument_id != str(
                    position.instrument_id
                ):
                    raise ValueError("hedge position identity cannot change owner or instrument")
                hedge_row.quantity = position.quantity
                hedge_row.cost_basis = position.cost_basis
                hedge_row.realized_pnl = position.realized_pnl
                hedge_row.updated_at_ns = ts_ns

        cash = books.cash(account_id)
        key = (str(account_id), "USD")
        balance = await self._session.get(models.Balance, key)
        if balance is None:
            self._session.add(
                models.Balance(
                    account_id=str(account_id),
                    currency="USD",
                    amount=cash,
                    updated_at_ns=ts_ns,
                )
            )
        else:
            balance.amount = cash
            balance.updated_at_ns = ts_ns
