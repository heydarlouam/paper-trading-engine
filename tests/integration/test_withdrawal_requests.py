"""Durable withdrawal requests, administrator decisions, and ledger posting."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import select

from tengine.core.events import AccountId
from tengine.persistence.models import User
from tengine.tenancy.scoping import mark_unscoped


async def _promote(app, trader) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == trader.email))).scalar_one()
        user.is_admin = True
        await session.commit()


@pytest.mark.asyncio
async def test_withdrawal_request_is_idempotent_and_admin_approval_posts_once(app, client, alice) -> None:
    await _promote(app, alice)
    before = (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()
    initial_cash = Decimal(before["cash"])
    request = await client.post(
        f"/accounts/{alice.account_id}/withdrawals",
        headers={**alice.headers, "Idempotency-Key": "withdrawal-request-01"},
        json={"amount": "125.50", "reason": "demo withdrawal request"},
    )
    assert request.status_code == 201, request.text
    request_id = request.json()["request_id"]
    replay = await client.post(
        f"/accounts/{alice.account_id}/withdrawals",
        headers={**alice.headers, "Idempotency-Key": "withdrawal-request-01"},
        json={"amount": "125.50", "reason": "demo withdrawal request"},
    )
    assert replay.status_code == 201
    assert replay.json()["request_id"] == request_id

    approved = await client.post(
        f"/admin/withdrawals/{request_id}/approve",
        headers=alice.headers,
        json={"reason": "approved for demo testing"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    after = (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()
    assert Decimal(after["cash"]) == initial_cash - Decimal("125.50")
    assert Decimal(after["withdrawals"]) == Decimal("125.50")
    assets, claims = app.state.books.ledger.accounting_equation(AccountId(alice.account_id))
    assert assets == claims
    assert app.state.books.ledger.is_balanced

    repeated = await client.post(
        f"/admin/withdrawals/{request_id}/approve",
        headers=alice.headers,
        json={"reason": "approved for demo testing"},
    )
    assert repeated.status_code == 200
    assert Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()["cash"]
    ) == initial_cash - Decimal("125.50")


@pytest.mark.asyncio
async def test_rejected_withdrawal_does_not_change_cash(client, app, alice) -> None:
    await _promote(app, alice)
    initial = Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()["cash"]
    )
    request = await client.post(
        f"/accounts/{alice.account_id}/withdrawals",
        headers={**alice.headers, "Idempotency-Key": "withdrawal-request-02"},
        json={"amount": "10", "reason": "do not process this"},
    )
    assert request.status_code == 201
    rejected = await client.post(
        f"/admin/withdrawals/{request.json()['request_id']}/reject",
        headers=alice.headers,
        json={"reason": "request rejected by administrator"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "REJECTED"
    current = Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()["cash"]
    )
    assert current == initial


@pytest.mark.asyncio
async def test_withdrawal_cannot_make_cash_negative(client, app, alice) -> None:
    await _promote(app, alice)
    request = await client.post(
        f"/accounts/{alice.account_id}/withdrawals",
        headers={**alice.headers, "Idempotency-Key": "withdrawal-request-03"},
        json={"amount": "999999999", "reason": "intentionally exceeds cash"},
    )
    assert request.status_code == 201
    response = await client.post(
        f"/admin/withdrawals/{request.json()['request_id']}/approve",
        headers=alice.headers,
        json={"reason": "attempted approval"},
    )
    assert response.status_code == 409
    assert app.state.books.cash(AccountId(alice.account_id)).is_positive



@pytest.mark.asyncio
async def test_concurrent_withdrawals_cannot_overdraw_account(app, client, alice) -> None:
    await _promote(app, alice)
    request_ids = []
    for key in ("withdrawal-race-001", "withdrawal-race-002"):
        response = await client.post(
            f"/accounts/{alice.account_id}/withdrawals",
            headers={**alice.headers, "Idempotency-Key": key},
            json={"amount": "60000", "reason": "concurrency reservation test"},
        )
        assert response.status_code == 201, response.text
        request_ids.append(response.json()["request_id"])

    responses = await asyncio.gather(*[
        client.post(
            f"/admin/withdrawals/{request_id}/approve",
            headers=alice.headers,
            json={"reason": "concurrent approval"},
        )
        for request_id in request_ids
    ])
    assert sorted(response.status_code for response in responses) == [200, 409]
    approved = await client.get("/admin/withdrawals?status=APPROVED", headers=alice.headers)
    rejected = await client.get("/admin/withdrawals?status=REJECTED", headers=alice.headers)
    assert approved.status_code == rejected.status_code == 200
    assert len(approved.json()) == 1
    assert len(rejected.json()) == 1
    assert Decimal(str(app.state.books.cash(AccountId(alice.account_id)))) == Decimal("40000")
