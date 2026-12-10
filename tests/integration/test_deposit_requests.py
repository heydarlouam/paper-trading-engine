"""Deposit requests are durable and only fund the ledger after admin approval."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from tengine.persistence.models import DepositRequest, User
from tengine.tenancy.scoping import mark_unscoped


async def _promote(app, trader) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == trader.email))).scalar_one()
        user.is_admin = True
        await session.commit()


@pytest.mark.asyncio
async def test_deposit_request_is_not_funded_until_approval_and_posts_once(
    app, client, alice
) -> None:
    await _promote(app, alice)
    before = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
    initial_cash = Decimal(before["cash"])
    request = await client.post(
        f"/accounts/{alice.account_id}/deposits",
        headers={**alice.headers, "Idempotency-Key": "deposit-request-001"},
        json={"amount": "75.25", "reason": "demo deposit request"},
    )
    assert request.status_code == 201, request.text
    request_id = request.json()["request_id"]
    unchanged = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
    assert Decimal(unchanged["cash"]) == initial_cash

    approved = await client.post(
        f"/admin/deposits/{request_id}/approve",
        headers=alice.headers,
        json={"reason": "approved for demo test"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    after = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
    assert Decimal(after["cash"]) == initial_cash + Decimal("75.25")
    assert Decimal(after["opening_balance"]) == Decimal(before["opening_balance"]) + Decimal(
        "75.25"
    )

    replay = await client.post(
        f"/admin/deposits/{request_id}/approve",
        headers=alice.headers,
        json={"reason": "approved for demo test"},
    )
    assert replay.status_code == 200
    final = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
    assert Decimal(final["cash"]) == initial_cash + Decimal("75.25")


@pytest.mark.asyncio
async def test_rejected_deposit_does_not_change_cash(app, client, alice) -> None:
    await _promote(app, alice)
    initial = Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()[
            "cash"
        ]
    )
    request = await client.post(
        f"/accounts/{alice.account_id}/deposits",
        headers={**alice.headers, "Idempotency-Key": "deposit-request-002"},
        json={"amount": "100", "reason": "request for test rejection"},
    )
    assert request.status_code == 201
    rejected = await client.post(
        f"/admin/deposits/{request.json()['request_id']}/reject",
        headers=alice.headers,
        json={"reason": "rejected by administrator"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "REJECTED"
    current = Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()[
            "cash"
        ]
    )
    assert current == initial


@pytest.mark.asyncio
async def test_processing_deposit_can_be_resumed_by_another_admin(
    app, client, alice, bob
) -> None:
    request = await client.post(
        f"/accounts/{alice.account_id}/deposits",
        headers={**alice.headers, "Idempotency-Key": "deposit-recovery-001"},
        json={"amount": "25", "reason": "recovery test"},
    )
    assert request.status_code == 201, request.text

    await _promote(app, alice)
    await _promote(app, bob)
    original_admin_id = (await client.get("/auth/me", headers=alice.headers)).json()["id"]
    request_id = request.json()["request_id"]

    async with app.state.session_factory() as session:
        mark_unscoped(session)
        row = await session.get(DepositRequest, request_id)
        assert row is not None
        row.status = "PROCESSING"
        row.decision_by = original_admin_id
        row.decision_reason = "original approval decision"
        await session.commit()

    resumed = await client.post(
        f"/admin/deposits/{request_id}/approve",
        headers=bob.headers,
        json={"reason": "retry after interrupted worker"},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "APPROVED"
    assert resumed.json()["decision_by"] == original_admin_id
    assert resumed.json()["decision_reason"] == "original approval decision"
