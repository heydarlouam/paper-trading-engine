"""Authorization, ledger posting and idempotency for admin adjustments."""
from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from tengine.core.events import AccountId
from tengine.persistence.models import User
from tengine.tenancy.scoping import mark_unscoped


async def _promote(app, trader) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (
            await session.execute(select(User).where(User.email == trader.email))
        ).scalar_one()
        user.is_admin = True
        await session.commit()


@pytest.mark.asyncio
async def test_non_admin_cannot_adjust_any_account(client, alice, bob) -> None:
    response = await client.post(
        f"/admin/accounts/{bob.account_id}/adjustments",
        headers={**alice.headers, "Idempotency-Key": "nonadmin-001"},
        json={"direction": "CREDIT", "amount": "10.00", "reason": "test credit"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_adjustments_are_ledger_backed_and_idempotent(app, client, alice, bob) -> None:
    await _promote(app, alice)
    before = (
        await client.get(f"/accounts/{bob.account_id}/balances", headers=bob.headers)
    ).json()
    initial = Decimal(before["cash"])

    credit = await client.post(
        f"/admin/accounts/{bob.account_id}/adjustments",
        headers={**alice.headers, "Idempotency-Key": "admin-credit-001"},
        json={"direction": "CREDIT", "amount": "25.50", "reason": "approved demo grant"},
    )
    assert credit.status_code == 201, credit.text
    assert Decimal(credit.json()["cash_balance"]) == initial + Decimal("25.50")
    credited_balance = (
        await client.get(f"/accounts/{bob.account_id}/balances", headers=bob.headers)
    ).json()
    assert Decimal(credited_balance["admin_adjustments"]) == Decimal("25.50")

    replay = await client.post(
        f"/admin/accounts/{bob.account_id}/adjustments",
        headers={**alice.headers, "Idempotency-Key": "admin-credit-001"},
        json={"direction": "CREDIT", "amount": "25.50", "reason": "approved demo grant"},
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["replayed"] is True
    assert Decimal(replay.json()["cash_balance"]) == initial + Decimal("25.50")

    debit = await client.post(
        f"/admin/accounts/{bob.account_id}/adjustments",
        headers={**alice.headers, "Idempotency-Key": "admin-debit-001"},
        json={"direction": "DEBIT", "amount": "5.25", "reason": "admin correction"},
    )
    assert debit.status_code == 201, debit.text
    assert Decimal(debit.json()["cash_balance"]) == initial + Decimal("20.25")
    final_balance = (
        await client.get(f"/accounts/{bob.account_id}/balances", headers=bob.headers)
    ).json()
    assert Decimal(final_balance["admin_adjustments"]) == Decimal("20.25")
    assets, claims = app.state.books.ledger.accounting_equation(AccountId(bob.account_id))
    assert assets == claims
    assert app.state.books.ledger.is_balanced

    conflict = await client.post(
        f"/admin/accounts/{bob.account_id}/adjustments",
        headers={**alice.headers, "Idempotency-Key": "admin-credit-001"},
        json={"direction": "CREDIT", "amount": "99.00", "reason": "different payload"},
    )
    assert conflict.status_code == 409

    history = await client.get(
        f"/admin/accounts/{bob.account_id}/adjustments", headers=alice.headers
    )
    assert history.status_code == 200, history.text
    assert len(history.json()) == 2
    assert {row["direction"] for row in history.json()} == {"CREDIT", "DEBIT"}
