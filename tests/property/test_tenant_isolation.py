"""ADR-0004's fourth compensating control, as a property.

> generate N accounts with randomized data; for every repository method, assert the
> result set is a subset of the calling tenant's rows

The scripted API tests check isolation on the paths someone thought to write. This
checks it over randomly generated data across every repository method, which is where a
predicate that is subtly wrong -- right for one account, wrong for two; right for a
plain query, wrong through a join -- actually shows up.

The `no leakage` assertion is deliberately one-directional and strict: a tenant may see
*fewer* rows than they own (a filter can be over-tight without being a security bug),
but never a single row they do not own.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tengine.core.events import AccountId, OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Money, Price, Quantity
from tengine.ledger.accounts import LedgerAccount
from tengine.persistence import models
from tengine.persistence.repositories import (
    AccountRepository,
    LedgerRepository,
    OrderRepository,
    PortfolioRepository,
)
from tengine.persistence.session import create_all, create_engine, create_session_factory
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import mark_unscoped

USERS = ("u0", "u1", "u2")

CONFIGURED = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@st.composite
def worlds(draw: st.DrawFn) -> list[tuple[str, str, int]]:
    """(user, account, row count) triples -- a randomised population of the database."""
    world: list[tuple[str, str, int]] = []
    for user in USERS:
        for index in range(draw(st.integers(min_value=1, max_value=2))):
            world.append((user, f"{user}-acct{index}", draw(st.integers(min_value=0, max_value=4))))
    return world


async def _populate(factory: object, world: list[tuple[str, str, int]]) -> None:
    async with factory() as session:  # type: ignore[operator]
        mark_unscoped(session)
        session.add(models.Instrument(id="AAPL", symbol="AAPL", asset_class="EQUITY"))
        for user in USERS:
            session.add(
                models.User(id=user, email=f"{user}@x.com", password_hash="x", created_at_ns=1)
            )
        await session.flush()

        for owner, account, _ in world:
            session.add(models.Account(id=account, user_id=owner, name=account, created_at_ns=1))
        await session.flush()

        for _, account, count in world:
            for index in range(count):
                key = f"{account}-{index}"
                session.add(
                    models.Order(
                        id=key,
                        account_id=account,
                        instrument_id="AAPL",
                        side=Side.BUY,
                        order_type=OrderType.MARKET,
                        time_in_force=TimeInForce.DAY,
                        status=OrderStatus.PENDING,
                        quantity=Quantity.from_int(10),
                        filled_quantity=Quantity.zero(),
                        created_at_ns=index,
                        updated_at_ns=index,
                    )
                )
                await session.flush()
                session.add(
                    models.Fill(
                        id=key,
                        order_id=key,
                        account_id=account,
                        instrument_id="AAPL",
                        side=Side.BUY,
                        price=Price.from_int(100),
                        quantity=Quantity.from_int(10),
                        fees=Money.zero(),
                        executed_at_ns=index,
                    )
                )
                session.add(
                    models.LedgerEntry(
                        id=f"{key}-dr",
                        txn_id=key,
                        account_id=account,
                        account_type=LedgerAccount.CASH.value,
                        debit=Money.from_int(100),
                        credit=Money.zero(),
                        idempotency_key=f"{key}-dr",
                        created_at_ns=index,
                    )
                )
            if count:
                session.add(
                    models.Position(
                        account_id=account,
                        instrument_id="AAPL",
                        quantity=Quantity.from_int(count),
                        cost_basis=Money.from_int(100 * count),
                        realized_pnl=Money.zero(),
                        updated_at_ns=1,
                    )
                )
        await session.commit()


def _tenant(user: str, world: list[tuple[str, str, int]]) -> TenantContext:
    owned = frozenset(AccountId(account) for owner, account, _ in world if owner == user)
    return TenantContext.for_user(user, owned)


async def _check(world: list[tuple[str, str, int]]) -> None:
    with tempfile.TemporaryDirectory() as directory:
        engine = create_engine(Path(directory) / "iso.db")
        await create_all(engine)
        factory = create_session_factory(engine)
        try:
            await _populate(factory, world)

            for user in USERS:
                tenant = _tenant(user, world)
                owned = {str(account) for account in tenant.account_ids}

                async with factory() as session:
                    orders = OrderRepository(session, tenant)
                    assert {row.account_id for row in await orders.list(limit=500)} <= owned
                    assert {row.account_id for row in await orders.fills(limit=500)} <= owned

                    portfolio = PortfolioRepository(session, tenant)
                    assert {row.account_id for row in await portfolio.positions()} <= owned

                    accounts = AccountRepository(session, tenant)
                    assert {row.id for row in await accounts.for_user()} <= owned

                    ledger = LedgerRepository(session, tenant)
                    for account in tenant.account_ids:
                        entries = await ledger.entries(account, limit=500)
                        assert {row.account_id for row in entries} <= owned

                # Every row belonging to someone else must be invisible by id, too.
                foreign = [
                    f"{account}-0" for owner, account, count in world if owner != user and count
                ]
                async with factory() as session:
                    orders = OrderRepository(session, tenant)
                    for order_id in foreign:
                        assert await orders.by_id(order_id) is None
        finally:
            await engine.dispose()


class TestIsolation:
    @CONFIGURED
    @given(worlds())
    def test_no_repository_returns_another_tenants_rows(
        self, world: list[tuple[str, str, int]]
    ) -> None:
        """Runs its own event loop: Hypothesis and pytest-asyncio do not compose, since
        the async fixture would be reused across generated examples."""
        asyncio.run(_check(world))


class TestAdminAccess:
    def test_an_admin_sees_every_account(self) -> None:
        """The deliberate hole, asserted so it stays deliberate. The leaderboard and the
        ops endpoints need it; it is one flag checked in one place."""
        world = [(user, f"{user}-acct0", 2) for user in USERS]

        async def check() -> None:
            with tempfile.TemporaryDirectory() as directory:
                engine = create_engine(Path(directory) / "admin.db")
                await create_all(engine)
                factory = create_session_factory(engine)
                try:
                    await _populate(factory, world)
                    async with factory() as session:
                        admin = TenantContext.for_admin("root")
                        found = await OrderRepository(session, admin).list(limit=500)
                        assert {row.account_id for row in found} == {
                            account for _, account, _ in world
                        }
                finally:
                    await engine.dispose()

        asyncio.run(check())
