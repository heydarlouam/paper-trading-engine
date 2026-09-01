"""Persistence layer: pragmas, fixed-point round-trips, and schema constraints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tengine.core.events import OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Money, Price, Quantity
from tengine.ledger.accounts import LedgerAccount
from tengine.persistence.models import (
    Account,
    Fill,
    Instrument,
    LedgerEntry,
    Order,
    User,
)
from tengine.persistence.session import (
    create_all,
    create_engine,
    create_session_factory,
    session_scope,
    verify_pragmas,
)
from tengine.tenancy.scoping import mark_unscoped


@pytest_asyncio.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    eng = create_engine(tmp_path / "test.db")
    await create_all(eng)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


async def seed(session: AsyncSession) -> tuple[User, Account, Instrument]:
    user = User(id="u1", email="a@b.c", password_hash="x", created_at_ns=1)
    account = Account(id="a1", user_id="u1", name="main", created_at_ns=1)
    instrument = Instrument(id="i1", symbol="AAPL", asset_class="EQUITY")
    session.add_all([user, account, instrument])
    await session.flush()
    return user, account, instrument


class TestPragmas:
    async def test_all_pragmas_are_actually_in_force(self, engine: AsyncEngine) -> None:
        pragmas = await verify_pragmas(engine)
        assert pragmas["journal_mode"].lower() == "wal"
        assert pragmas["foreign_keys"] == "1", "off by default; FKs would be decorative"
        assert pragmas["busy_timeout"] == "5000"

    async def test_foreign_keys_are_enforced(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        with pytest.raises(IntegrityError):
            async with session_scope(factory) as session:
                session.add(Account(id="a9", user_id="ghost", name="x", created_at_ns=1))


class TestFixedPointRoundTrip:
    async def test_money_survives_a_round_trip_exactly(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_scope(factory) as session:
            await seed(session)
            session.add(
                Order(
                    id="o1",
                    account_id="a1",
                    instrument_id="i1",
                    side=Side.BUY,
                    order_type=OrderType.LIMIT,
                    time_in_force=TimeInForce.DAY,
                    status=OrderStatus.NEW,
                    quantity=Quantity.parse("1.5"),
                    filled_quantity=Quantity.zero(),
                    limit_price=Price.parse("187.559999999"),
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )

        async with factory() as session:
            mark_unscoped(session)
            order = (await session.execute(select(Order))).scalar_one()
            assert order.limit_price == Price.parse("187.559999999")
            assert order.quantity == Quantity.parse("1.5")
            assert order.stop_price is None
            # Typed on the way out, not a bare int.
            assert isinstance(order.limit_price, Price)

    async def test_stored_as_integer_not_float(
        self, factory: async_sessionmaker[AsyncSession], engine: AsyncEngine
    ) -> None:
        from sqlalchemy import text

        async with session_scope(factory) as session:
            await seed(session)
            session.add(
                Order(
                    id="o1",
                    account_id="a1",
                    instrument_id="i1",
                    side=Side.BUY,
                    order_type=OrderType.MARKET,
                    time_in_force=TimeInForce.DAY,
                    status=OrderStatus.FILLED,
                    quantity=Quantity.parse("0.2"),
                    filled_quantity=Quantity.parse("0.2"),
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            await session.flush()
            session.add(
                Fill(
                    id="f1",
                    order_id="o1",
                    account_id="a1",
                    instrument_id="i1",
                    side=Side.BUY,
                    price=Price.parse("0.1"),
                    quantity=Quantity.parse("0.2"),
                    fees=Money.zero(),
                    executed_at_ns=1,
                )
            )

        async with engine.connect() as connection:
            raw = await connection.execute(text("SELECT typeof(price), price FROM fills"))
            type_name, value = raw.one()

        assert type_name == "integer", "money must never be stored as a float"
        assert value == 100_000_000  # 0.1 at scale 9

    async def test_wrong_unit_is_rejected_at_the_column(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Unit safety holds at the storage boundary, not just in memory."""
        with pytest.raises((StatementError, TypeError)):
            async with session_scope(factory) as session:
                await seed(session)
                session.add(
                    Order(
                        id="o2",
                        account_id="a1",
                        instrument_id="i1",
                        side=Side.BUY,
                        order_type=OrderType.LIMIT,
                        time_in_force=TimeInForce.DAY,
                        status=OrderStatus.NEW,
                        quantity=Quantity.from_int(1),
                        filled_quantity=Quantity.zero(),
                        limit_price=Money.from_int(100),  # type: ignore[arg-type]
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )


class TestSchemaConstraints:
    async def test_enums_persist_as_readable_text(
        self, factory: async_sessionmaker[AsyncSession], engine: AsyncEngine
    ) -> None:
        from sqlalchemy import text

        async with session_scope(factory) as session:
            await seed(session)
            session.add(
                Order(
                    id="o1",
                    account_id="a1",
                    instrument_id="i1",
                    side=Side.SELL,
                    order_type=OrderType.MARKET,
                    time_in_force=TimeInForce.IOC,
                    status=OrderStatus.NEW,
                    quantity=Quantity.from_int(1),
                    filled_quantity=Quantity.zero(),
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )

        async with engine.connect() as connection:
            row = await connection.execute(text("SELECT side, order_type FROM orders"))
            assert row.one() == ("SELL", "MARKET")

    async def test_limit_order_without_a_limit_price_is_rejected(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        with pytest.raises(IntegrityError):
            async with session_scope(factory) as session:
                await seed(session)
                session.add(
                    Order(
                        id="o3",
                        account_id="a1",
                        instrument_id="i1",
                        side=Side.BUY,
                        order_type=OrderType.LIMIT,
                        time_in_force=TimeInForce.DAY,
                        status=OrderStatus.NEW,
                        quantity=Quantity.from_int(1),
                        filled_quantity=Quantity.zero(),
                        limit_price=None,
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )

    async def test_filled_quantity_cannot_exceed_order_quantity(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        with pytest.raises(IntegrityError):
            async with session_scope(factory) as session:
                await seed(session)
                session.add(
                    Order(
                        id="o4",
                        account_id="a1",
                        instrument_id="i1",
                        side=Side.BUY,
                        order_type=OrderType.MARKET,
                        time_in_force=TimeInForce.DAY,
                        status=OrderStatus.NEW,
                        quantity=Quantity.from_int(10),
                        filled_quantity=Quantity.from_int(11),
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )

    async def test_ledger_idempotency_key_blocks_double_posting(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A retried post must be rejected, not double-counted."""
        async with session_scope(factory) as session:
            await seed(session)
            session.add(
                LedgerEntry(
                    id="l1",
                    txn_id="t1",
                    account_id="a1",
                    account_type=LedgerAccount.CASH.value,
                    debit=Money.from_int(100),
                    credit=Money.zero(),
                    idempotency_key="fill:f1:cash",
                    created_at_ns=1,
                )
            )

        with pytest.raises(IntegrityError):
            async with session_scope(factory) as session:
                session.add(
                    LedgerEntry(
                        id="l2",
                        txn_id="t2",
                        account_id="a1",
                        account_type=LedgerAccount.CASH.value,
                        debit=Money.from_int(100),
                        credit=Money.zero(),
                        idempotency_key="fill:f1:cash",
                        created_at_ns=2,
                    )
                )

    async def test_ledger_rejects_an_unknown_account_type(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        with pytest.raises(IntegrityError):
            async with session_scope(factory) as session:
                await seed(session)
                session.add(
                    LedgerEntry(
                        id="l3",
                        txn_id="t3",
                        account_id="a1",
                        account_type="SLUSH_FUND",
                        debit=Money.from_int(1),
                        credit=Money.zero(),
                        idempotency_key="k3",
                        created_at_ns=1,
                    )
                )


class TestSessionScope:
    async def test_rolls_back_on_exception(self, factory: async_sessionmaker[AsyncSession]) -> None:
        with pytest.raises(RuntimeError):
            async with session_scope(factory) as session:
                await seed(session)
                raise RuntimeError("boom")

        async with factory() as session:
            mark_unscoped(session)
            assert (await session.execute(select(User))).scalars().all() == []
