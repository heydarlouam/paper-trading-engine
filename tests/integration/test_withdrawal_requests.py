"""Durable withdrawal requests, administrator decisions, and ledger posting."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from tengine.core.events import AccountId
from tengine.core.fixed import Money
from tengine.persistence.models import User, WithdrawalRequest
from tengine.tenancy.scoping import mark_unscoped


async def _promote(app, trader) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == trader.email))).scalar_one()
        user.is_admin = True
        await session.commit()


@pytest.mark.asyncio
async def test_withdrawal_request_is_idempotent_and_admin_approval_posts_once(
    app, client, alice
) -> None:
    await _promote(app, alice)
    before = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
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
    after = (
        await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
    ).json()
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
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()[
            "cash"
        ]
    ) == initial_cash - Decimal("125.50")


@pytest.mark.asyncio
async def test_rejected_withdrawal_does_not_change_cash(client, app, alice) -> None:
    await _promote(app, alice)
    initial = Decimal(
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()[
            "cash"
        ]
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
        (await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)).json()[
            "cash"
        ]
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
async def test_concurrent_retries_with_same_idempotency_key_create_one_request(
    client, alice
) -> None:
    async def create() -> httpx.Response:
        return await client.post(
            f"/accounts/{alice.account_id}/withdrawals",
            headers={**alice.headers, "Idempotency-Key": "withdrawal-concurrent-retry"},
            json={"amount": "25", "reason": "same request sent twice"},
        )

    first, second = await asyncio.gather(create(), create())
    assert first.status_code == second.status_code == 201
    assert first.json()["request_id"] == second.json()["request_id"]
    rows = await client.get(f"/accounts/{alice.account_id}/withdrawals", headers=alice.headers)
    assert rows.status_code == 200
    assert len(rows.json()) == 1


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

    responses = await asyncio.gather(
        *[
            client.post(
                f"/admin/withdrawals/{request_id}/approve",
                headers=alice.headers,
                json={"reason": "concurrent approval"},
            )
            for request_id in request_ids
        ]
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    approved = await client.get("/admin/withdrawals?status=APPROVED", headers=alice.headers)
    rejected = await client.get("/admin/withdrawals?status=REJECTED", headers=alice.headers)
    assert approved.status_code == rejected.status_code == 200
    assert len(approved.json()) == 1
    assert len(rejected.json()) == 1
    assert Decimal(str(app.state.books.cash(AccountId(alice.account_id)))) == Decimal("40000")


@pytest.mark.asyncio
async def test_pending_orders_do_not_reserve_margin_for_virtual_withdrawals(client, app) -> None:
    from tests.integration.conftest import Trader

    trader = await Trader(client, "withdrawal-margin@example.com").register(mode="MARGIN")
    # Approval is an administrator action. Without the promotion the request is
    # refused with 403 at the authorisation boundary and never reaches the reserve
    # check this test is about.
    await _promote(app, trader)
    await trader.quote(symbol="XAUUSD", bid="3001", ask="3002", bid_size="1", ask_size="1")
    order = await trader.place(
        symbol="XAUUSD", order_type="LIMIT", limit_price="3000", quantity="0.10"
    )
    assert order.status_code == 201, order.text

    request = await client.post(
        f"/accounts/{trader.account_id}/withdrawals",
        headers={**trader.headers, "Idempotency-Key": "withdrawal-reserve-001"},
        json={"amount": "99999.50", "reason": "try to drain reserved funds"},
    )
    assert request.status_code == 201
    approval = await client.post(
        f"/admin/withdrawals/{request.json()['request_id']}/approve",
        headers=trader.headers,
        json={"reason": "pending orders do not reserve margin"},
    )
    assert approval.status_code == 200
    listed = await client.get(f"/accounts/{trader.account_id}/withdrawals", headers=trader.headers)
    assert listed.status_code == 200
    assert listed.json()[0]["status"] == "APPROVED"
    assert app.state.books.balance(AccountId(trader.account_id)) == Money.parse("0.50")


@pytest.mark.asyncio
async def test_processing_withdrawal_can_be_resumed_by_another_admin(
    app, client, alice, bob
) -> None:
    request = await client.post(
        f"/accounts/{alice.account_id}/withdrawals",
        headers={**alice.headers, "Idempotency-Key": "withdrawal-recovery-001"},
        json={"amount": "25", "reason": "recovery test"},
    )
    assert request.status_code == 201, request.text

    await _promote(app, alice)
    await _promote(app, bob)
    original_admin_id = (await client.get("/auth/me", headers=alice.headers)).json()["id"]
    request_id = request.json()["request_id"]

    async with app.state.session_factory() as session:
        mark_unscoped(session)
        row = await session.get(WithdrawalRequest, request_id)
        assert row is not None
        row.status = "PROCESSING"
        row.decision_by = original_admin_id
        row.decision_reason = "original approval decision"
        await session.commit()

    resumed = await client.post(
        f"/admin/withdrawals/{request_id}/approve",
        headers=bob.headers,
        json={"reason": "retry after interrupted worker"},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "APPROVED"
    assert resumed.json()["decision_by"] == original_admin_id
    assert resumed.json()["decision_reason"] == "original approval decision"
