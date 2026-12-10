"""PostgreSQL RLS tests use a restricted application role, not the table owner."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from tengine.core.events import AccountId
from tengine.core.fixed import Money
from tengine.persistence.models import (
    Account,
    DepositRequest,
    LedgerEntry,
    User,
    UserStatusEvent,
    WithdrawalRequest,
)
from tengine.persistence.session import (
    acquire_postgres_writer_lock,
    create_engine,
    create_session_factory,
    release_postgres_writer_lock,
    verify_schema,
)
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import bind_tenant, mark_unscoped


@pytest.mark.asyncio
async def test_postgres_rls_restricts_raw_queries_and_writes() -> None:
    url = os.environ.get("TENGINE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TENGINE_TEST_POSTGRES_URL is not configured")

    engine = create_engine(url)
    factory = create_session_factory(engine)
    await verify_schema(engine)
    user_a, user_b = str(uuid4()), str(uuid4())
    account_a, account_b = str(uuid4()), str(uuid4())
    unauthorized_account = str(uuid4())

    try:
        async with factory() as session:
            mark_unscoped(session)
            session.add_all(
                [
                    User(
                        id=user_a,
                        email=f"{user_a}@example.test",
                        password_hash="not-a-real-hash",
                        is_admin=False,
                        created_at_ns=1,
                    ),
                    User(
                        id=user_b,
                        email=f"{user_b}@example.test",
                        password_hash="not-a-real-hash",
                        is_admin=False,
                        created_at_ns=1,
                    ),
                    Account(
                        id=account_a,
                        user_id=user_a,
                        name="Default",
                        base_currency="USD",
                        mode="MARGIN",
                        created_at_ns=1,
                    ),
                    Account(
                        id=account_b,
                        user_id=user_b,
                        name="Default",
                        base_currency="USD",
                        mode="MARGIN",
                        created_at_ns=1,
                    ),
                    WithdrawalRequest(
                        id=str(uuid4()),
                        account_id=account_a,
                        requester_user_id=user_a,
                        amount=Money.parse("10"),
                        reason="tenant A",
                        status="PENDING",
                        decision_reason=None,
                        decision_by=None,
                        idempotency_key="withdrawal-a",
                        created_at_ns=1,
                        updated_at_ns=1,
                    ),
                    WithdrawalRequest(
                        id=str(uuid4()),
                        account_id=account_b,
                        requester_user_id=user_b,
                        amount=Money.parse("20"),
                        reason="tenant B",
                        status="PENDING",
                        decision_reason=None,
                        decision_by=None,
                        idempotency_key="withdrawal-b",
                        created_at_ns=1,
                        updated_at_ns=1,
                    ),
                    DepositRequest(
                        id=str(uuid4()),
                        account_id=account_a,
                        requester_user_id=user_a,
                        amount=Money.parse("30"),
                        reason="tenant A",
                        status="PENDING",
                        decision_reason=None,
                        decision_by=None,
                        idempotency_key="deposit-a",
                        created_at_ns=1,
                        updated_at_ns=1,
                    ),
                    DepositRequest(
                        id=str(uuid4()),
                        account_id=account_b,
                        requester_user_id=user_b,
                        amount=Money.parse("40"),
                        reason="tenant B",
                        status="PENDING",
                        decision_reason=None,
                        decision_by=None,
                        idempotency_key="deposit-b",
                        created_at_ns=1,
                        updated_at_ns=1,
                    ),
                    LedgerEntry(
                        id=f"txn-deposit-{account_a}-1234567890123456789#0",
                        txn_id=f"txn-deposit-{account_a}-1234567890123456789",
                        account_id=account_a,
                        account_type="CASH",
                        currency="USD",
                        debit=Money.parse("1"),
                        credit=Money.zero(),
                        idempotency_key="postgres-long-ledger-id",
                        created_at_ns=1,
                    ),
                    UserStatusEvent(
                        id=str(uuid4()),
                        target_user_id=user_a,
                        actor_user_id=user_b,
                        is_active=False,
                        reason="RLS test",
                        idempotency_key="user-status-a",
                        created_at_ns=1,
                    ),
                    UserStatusEvent(
                        id=str(uuid4()),
                        target_user_id=user_b,
                        actor_user_id=user_a,
                        is_active=False,
                        reason="RLS test",
                        idempotency_key="user-status-b",
                        created_at_ns=1,
                    ),
                ]
            )
            await session.commit()

        async with factory() as session:
            bind_tenant(
                session,
                TenantContext(
                    user_id=user_a,
                    account_ids=frozenset({AccountId(account_a)}),
                    unrestricted=False,
                ),
            )
            visible_accounts = (
                (await session.execute(text("SELECT id FROM accounts ORDER BY id"))).scalars().all()
            )
            visible_users = (
                (await session.execute(text("SELECT id FROM users ORDER BY id"))).scalars().all()
            )
            assert visible_accounts == [account_a]
            assert visible_users == [user_a]
            long_txn_ids = (
                (await session.execute(text("SELECT txn_id FROM ledger_entries"))).scalars().all()
            )
            assert long_txn_ids == [f"txn-deposit-{account_a}-1234567890123456789"]
            visible_status_targets = (
                (await session.execute(text("SELECT target_user_id FROM user_status_events")))
                .scalars()
                .all()
            )
            assert visible_status_targets == [user_a]
            assert (
                await session.execute(text("SELECT account_id FROM withdrawal_requests"))
            ).scalars().all() == [account_a]
            assert (
                await session.execute(text("SELECT account_id FROM deposit_requests"))
            ).scalars().all() == [account_a]

        async with factory() as session:
            bind_tenant(
                session,
                TenantContext(
                    user_id=user_a,
                    account_ids=frozenset({AccountId(account_a)}),
                    unrestricted=False,
                ),
            )
            session.add(
                Account(
                    id=unauthorized_account,
                    user_id=user_b,
                    name="Unauthorized",
                    base_currency="USD",
                    mode="MARGIN",
                    created_at_ns=2,
                )
            )
            with pytest.raises(DBAPIError):
                await session.commit()
            await session.rollback()
    finally:
        async with factory() as session:
            mark_unscoped(session)
            await session.execute(delete(LedgerEntry).where(LedgerEntry.account_id == account_a))
            await session.execute(
                delete(UserStatusEvent).where(UserStatusEvent.target_user_id.in_([user_a, user_b]))
            )
            await session.execute(
                delete(WithdrawalRequest).where(
                    WithdrawalRequest.account_id.in_([account_a, account_b])
                )
            )
            await session.execute(
                delete(DepositRequest).where(DepositRequest.account_id.in_([account_a, account_b]))
            )
            await session.execute(
                delete(Account).where(Account.id.in_([account_a, account_b, unauthorized_account]))
            )
            await session.execute(delete(User).where(User.id.in_([user_a, user_b])))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_advisory_lock_rejects_a_second_engine_writer() -> None:
    url = os.environ.get("TENGINE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TENGINE_TEST_POSTGRES_URL is not configured")

    engine = create_engine(url)
    lock = await acquire_postgres_writer_lock(engine)
    assert lock is not None
    try:
        with pytest.raises(RuntimeError, match="single-writer lock"):
            await acquire_postgres_writer_lock(engine)
    finally:
        await release_postgres_writer_lock(lock)

    second_lock = await acquire_postgres_writer_lock(engine)
    assert second_lock is not None
    await release_postgres_writer_lock(second_lock)
    await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_withdrawal_decision_row_lock_serializes_admins() -> None:
    url = os.environ.get("TENGINE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TENGINE_TEST_POSTGRES_URL is not configured")

    engine = create_engine(url)
    factory = create_session_factory(engine)
    user_id, account_id, request_id = str(uuid4()), str(uuid4()), str(uuid4())
    first_has_lock = asyncio.Event()
    release_first = asyncio.Event()
    observed_status: list[str] = []

    try:
        async with factory() as session:
            mark_unscoped(session)
            user = User(
                id=user_id,
                email=f"{user_id}@lock.test",
                password_hash="not-a-real-hash",
                is_admin=False,
                created_at_ns=1,
            )
            account = Account(
                id=account_id,
                user_id=user_id,
                name="Default",
                base_currency="USD",
                mode="MARGIN",
                created_at_ns=1,
            )
            request = WithdrawalRequest(
                id=request_id,
                account_id=account_id,
                requester_user_id=user_id,
                amount=Money.parse("10"),
                reason="row lock test",
                status="PENDING",
                decision_reason=None,
                decision_by=None,
                idempotency_key="row-lock-key",
                created_at_ns=1,
                updated_at_ns=1,
            )
            session.add_all([user, account, request])
            await session.commit()

        async def first_decision() -> None:
            async with factory() as session:
                mark_unscoped(session)
                async with session.begin():
                    row = (
                        await session.execute(
                            select(WithdrawalRequest)
                            .where(WithdrawalRequest.id == request_id)
                            .with_for_update()
                        )
                    ).scalar_one()
                    row.status = "PROCESSING"
                    first_has_lock.set()
                    await release_first.wait()

        async def second_decision() -> None:
            await first_has_lock.wait()
            async with factory() as session:
                mark_unscoped(session)
                async with session.begin():
                    row = (
                        await session.execute(
                            select(WithdrawalRequest)
                            .where(WithdrawalRequest.id == request_id)
                            .with_for_update()
                        )
                    ).scalar_one()
                    observed_status.append(row.status)
                    row.status = "APPROVED"

        first_task = asyncio.create_task(first_decision())
        await first_has_lock.wait()
        second_task = asyncio.create_task(second_decision())
        await asyncio.sleep(0.1)
        assert not second_task.done(), "second administrator must wait for the row lock"
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=5)
        assert observed_status == ["PROCESSING"]

    finally:
        async with factory() as session:
            mark_unscoped(session)
            await session.execute(
                delete(WithdrawalRequest).where(WithdrawalRequest.id == request_id)
            )
            await session.execute(delete(Account).where(Account.id == account_id))
            await session.execute(delete(User).where(User.id == user_id))
            await session.commit()
        await engine.dispose()
