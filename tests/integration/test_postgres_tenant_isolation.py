"""Tenant isolation where it is actually enforced: the database, under RLS.

The existing RLS test proves that a tenant cannot *read* another tenant's rows. This file
covers the rest of the surface the promise needs: writes and deletes against a foreign
row, what an administrator context is allowed to see, what happens when no tenant context
is set at all (fail closed), and whether the API's own answer agrees with the database's.

All of it runs as the restricted application role (NOSUPERUSER, NOBYPASSRLS). Running
these tests as the table owner or a superuser would prove nothing: both bypass
row-level security by definition.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import delete, text

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.core.events import AccountId
from tengine.core.fixed import Money
from tengine.persistence.models import Account, User, WithdrawalRequest
from tengine.persistence.session import create_engine, create_session_factory
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import TenantScopeMissing, bind_tenant, mark_unscoped

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"


@asynccontextmanager
async def _factory(url: str) -> AsyncIterator[object]:
    engine = create_engine(url)
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _seed_two_tenants(factory) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """Two users, two accounts, one withdrawal request each."""
    ids = {
        "user_a": str(uuid4()),
        "user_b": str(uuid4()),
        "account_a": str(uuid4()),
        "account_b": str(uuid4()),
        "request_a": str(uuid4()),
        "request_b": str(uuid4()),
    }
    async with factory() as session:
        mark_unscoped(session)
        session.add_all(
            [
                User(
                    id=ids["user_a"],
                    email=f"{ids['user_a']}@isolation.test",
                    password_hash="not-a-real-hash",
                    is_admin=False,
                    created_at_ns=1,
                ),
                User(
                    id=ids["user_b"],
                    email=f"{ids['user_b']}@isolation.test",
                    password_hash="not-a-real-hash",
                    is_admin=False,
                    created_at_ns=1,
                ),
                Account(
                    id=ids["account_a"],
                    user_id=ids["user_a"],
                    name="A",
                    base_currency="USD",
                    mode="MARGIN",
                    created_at_ns=1,
                ),
                Account(
                    id=ids["account_b"],
                    user_id=ids["user_b"],
                    name="B",
                    base_currency="USD",
                    mode="MARGIN",
                    created_at_ns=1,
                ),
            ]
        )
        await session.commit()

    async with factory() as session:
        mark_unscoped(session)
        session.add_all(
            [
                WithdrawalRequest(
                    id=ids["request_a"],
                    account_id=ids["account_a"],
                    requester_user_id=ids["user_a"],
                    amount=Money.parse("10"),
                    reason="A",
                    status="PENDING",
                    decision_reason=None,
                    decision_by=None,
                    idempotency_key=f"key-{ids['request_a']}",
                    created_at_ns=1,
                    updated_at_ns=1,
                ),
                WithdrawalRequest(
                    id=ids["request_b"],
                    account_id=ids["account_b"],
                    requester_user_id=ids["user_b"],
                    amount=Money.parse("20"),
                    reason="B",
                    status="PENDING",
                    decision_reason=None,
                    decision_by=None,
                    idempotency_key=f"key-{ids['request_b']}",
                    created_at_ns=1,
                    updated_at_ns=1,
                ),
            ]
        )
        await session.commit()
    return ids


async def _cleanup(factory, ids: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    async with factory() as session:
        mark_unscoped(session)
        await session.execute(
            delete(WithdrawalRequest).where(
                WithdrawalRequest.id.in_([ids["request_a"], ids["request_b"]])
            )
        )
        await session.execute(
            delete(Account).where(Account.id.in_([ids["account_a"], ids["account_b"]]))
        )
        await session.execute(delete(User).where(User.id.in_([ids["user_a"], ids["user_b"]])))
        await session.commit()


class TestRowLevelSecurity:
    async def test_a_tenant_cannot_update_another_tenants_rows(
        self, postgres_database: str
    ) -> None:
        async with _factory(postgres_database) as factory:
            ids = await _seed_two_tenants(factory)
            try:
                async with factory() as session:
                    bind_tenant(
                        session,
                        TenantContext.for_user(
                            ids["user_a"], frozenset({AccountId(ids["account_a"])})
                        ),
                    )
                    updated = await session.execute(
                        text("UPDATE withdrawal_requests SET amount = 999 WHERE id = :request"),
                        {"request": ids["request_b"]},
                    )
                    await session.commit()

                assert updated.rowcount == 0, "RLS let tenant A update tenant B's request"

                async with factory() as session:
                    mark_unscoped(session)
                    amount = await session.scalar(
                        text("SELECT amount FROM withdrawal_requests WHERE id = :request"),
                        {"request": ids["request_b"]},
                    )
                assert int(amount) == Money.parse("20").raw
            finally:
                await _cleanup(factory, ids)

    async def test_a_tenant_cannot_delete_another_tenants_rows(
        self, postgres_database: str
    ) -> None:
        async with _factory(postgres_database) as factory:
            ids = await _seed_two_tenants(factory)
            try:
                async with factory() as session:
                    bind_tenant(
                        session,
                        TenantContext.for_user(
                            ids["user_a"], frozenset({AccountId(ids["account_a"])})
                        ),
                    )
                    deleted = await session.execute(
                        text("DELETE FROM withdrawal_requests WHERE id = :request"),
                        {"request": ids["request_b"]},
                    )
                    await session.commit()

                assert deleted.rowcount == 0, "RLS let tenant A delete tenant B's request"

                async with factory() as session:
                    mark_unscoped(session)
                    still_there = await session.scalar(
                        text("SELECT count(*) FROM withdrawal_requests WHERE id = :request"),
                        {"request": ids["request_b"]},
                    )
                assert still_there == 1
            finally:
                await _cleanup(factory, ids)

    async def test_an_administrator_context_sees_every_account(
        self, postgres_database: str
    ) -> None:
        """The admin reach is deliberate, and it comes from the unscoped flag.

        An administrator is not a superuser: the same ``tengine.unscoped`` setting that
        the projection writer uses is what opens the view, so the API and the database
        agree about who is unrestricted.
        """
        async with _factory(postgres_database) as factory:
            ids = await _seed_two_tenants(factory)
            try:
                async with factory() as session:
                    bind_tenant(session, TenantContext.for_admin(ids["user_a"]))
                    accounts = (
                        (
                            await session.execute(
                                text("SELECT id FROM accounts WHERE id IN (:a, :b) ORDER BY id"),
                                {"a": ids["account_a"], "b": ids["account_b"]},
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert set(accounts) == {ids["account_a"], ids["account_b"]}
            finally:
                await _cleanup(factory, ids)

    async def test_an_application_session_without_a_scope_refuses_to_query(
        self, postgres_database: str
    ) -> None:
        """Fail closed, loudly: the session raises instead of returning every row.

        This is the ORM-level guard. It runs *before* SQL reaches the database, so the
        caller gets a named error rather than a query that quietly returns nothing --
        both are safe, and only one of them is debuggable.
        """
        async with _factory(postgres_database) as factory:
            ids = await _seed_two_tenants(factory)
            try:
                async with factory() as session:
                    with pytest.raises(TenantScopeMissing):
                        await session.scalar(text("SELECT count(*) FROM withdrawal_requests"))
            finally:
                await _cleanup(factory, ids)

    async def test_a_raw_connection_without_a_scope_reads_nothing(
        self, postgres_database: str
    ) -> None:
        """Fail closed at the database: no context means no rows, not all of them.

        A connection that never called ``set_config`` leaves the transaction-local
        setting unset, ``current_setting(..., true)`` returns NULL, and NULL is not
        '1' -- so the policy denies. Getting this backwards is the one mistake that
        turns RLS into decoration.
        """
        async with _factory(postgres_database) as factory:
            ids = await _seed_two_tenants(factory)
        engine = create_engine(postgres_database)
        try:
            async with engine.connect() as connection:
                visible = await connection.scalar(
                    text("SELECT count(*) FROM withdrawal_requests WHERE id IN (:a, :b)"),
                    {"a": ids["request_a"], "b": ids["request_b"]},
                )
                accounts = await connection.scalar(
                    text("SELECT count(*) FROM accounts WHERE id IN (:a, :b)"),
                    {"a": ids["account_a"], "b": ids["account_b"]},
                )
        finally:
            await engine.dispose()
            async with _factory(postgres_database) as factory:
                await _cleanup(factory, ids)

        assert visible == 0, "a connection with no tenant context must see no tenant rows"
        assert accounts == 0

    async def test_application_authorization_agrees_with_the_database(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """The API refuses the foreign account, and so does the database.

        Two different mechanisms, one answer: the request is denied at the HTTP boundary
        and the row is invisible underneath it. A contradiction between them would mean
        one of the two is wrong about who owns the account.
        """
        database = postgres_database
        settings = Settings(
            secret_key=SECRET,
            database_url=database,
            journal_path=tmp_path / "isolation.jsonl",
            market_store_path=tmp_path / "isolation.duckdb",
            web_root=tmp_path / "no-dashboard",
            seed_deposit="1000",
            feed="none",
            margin_watch=False,
            rate_limit_enabled=False,
        )
        application = create_app(settings)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=application), base_url="http://testserver"
            ) as client:
                tokens: list[str] = []
                accounts: list[str] = []
                for index in range(2):
                    created = await client.post(
                        "/auth/register",
                        json={
                            "email": f"isolation-{uuid4()}@example.com",
                            "password": "correct horse battery",
                        },
                    )
                    assert created.status_code == 201
                    tokens.append(created.json()["access_token"])
                    own = await client.get(
                        "/accounts", headers={"Authorization": f"Bearer {tokens[index]}"}
                    )
                    accounts.append(own.json()[0]["id"])

                foreign = await client.get(
                    f"/accounts/{accounts[1]}/balances",
                    headers={"Authorization": f"Bearer {tokens[0]}"},
                )

            assert foreign.status_code in {403, 404}, foreign.text

            engine = create_engine(database)
            factory = create_session_factory(engine)
            try:
                async with factory() as session:
                    bind_tenant(
                        session,
                        TenantContext.for_user("someone", frozenset({AccountId(accounts[0])})),
                    )
                    visible = await session.scalar(
                        text("SELECT count(*) FROM accounts WHERE id = :id"),
                        {"id": accounts[1]},
                    )
            finally:
                await engine.dispose()

        assert visible == 0, "the database showed a row the API had just refused"
