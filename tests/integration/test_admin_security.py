"""Administrator authorisation and tenant isolation, over the real application.

These tests exist because the admin routers reach every account: one missing check
there is a cross-tenant read or a money movement, not a cosmetic leak. Each test states
the rule it pins, and the 404/403 split is deliberate -- 404 where confirming existence
would itself leak, 403 where the caller is known and the role is what is missing.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from sqlalchemy import select

from tengine.persistence.models import User
from tengine.tenancy.scoping import mark_unscoped
from tests.integration.conftest import Trader

KEY = "admin-security-key-001"


async def promote(app, trader) -> str:
    """Make a registered trader an administrator, and return their user id."""
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == trader.email))).scalar_one()
        user.is_admin = True
        user_id = user.id
        await session.commit()
    return user_id


async def suspend(app, email: str) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == email))).scalar_one()
        user.is_active = False
        await session.commit()


ADMIN_CALLS = [
    (
        "post",
        "/admin/accounts/{account}/adjustments",
        {"amount": "5", "direction": "CREDIT", "reason": "test credit"},
    ),
    ("get", "/admin/accounts/{account}/adjustments", None),
    ("get", "/admin/withdrawals", None),
    ("post", "/admin/withdrawals/missing/approve", {"reason": "approve attempt"}),
    ("post", "/admin/withdrawals/missing/reject", {"reason": "reject attempt"}),
    ("get", "/admin/deposits", None),
    ("post", "/admin/deposits/missing/approve", {"reason": "approve attempt"}),
    ("post", "/admin/deposits/missing/reject", {"reason": "reject attempt"}),
]


class TestOrdinaryUsersCannotReachAdminEndpoints:
    @pytest.mark.parametrize(("method", "path", "body"), ADMIN_CALLS)
    async def test_every_admin_route_refuses_a_normal_user(
        self,
        client: httpx.AsyncClient,
        alice: Trader,
        method: str,
        path: str,
        body: dict[str, object] | None,
    ) -> None:
        headers = {**alice.headers, "Idempotency-Key": KEY}
        request = getattr(client, method)
        response = await (
            request(path.format(account=alice.account_id), headers=headers)
            if body is None
            else request(path.format(account=alice.account_id), headers=headers, json=body)
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "administrator access required"

    async def test_a_normal_user_cannot_change_their_own_status(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        me = (await client.get("/auth/me", headers=alice.headers)).json()
        response = await client.patch(
            f"/admin/users/{me['id']}/status",
            headers={**alice.headers, "Idempotency-Key": KEY},
            json={"is_active": True, "reason": "self service promotion"},
        )
        assert response.status_code == 403

    async def test_an_unauthenticated_caller_cannot_reach_them(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        for method, path, body in ADMIN_CALLS:
            request = getattr(client, method)
            url = path.format(account=alice.account_id)
            response = await (request(url) if body is None else request(url, json=body))
            assert response.status_code == 401, path


class TestRoleCannotBeSelfAssigned:
    async def test_registration_does_not_accept_an_admin_flag(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.post(
            "/auth/register",
            json={
                "email": "sneaky@example.com",
                "password": "correct horse battery staple",
                "is_admin": True,
            },
        )
        assert response.status_code == 422, "extra fields are forbidden, not ignored"

    async def test_a_token_claim_cannot_grant_the_role(
        self, client: httpx.AsyncClient, app, alice: Trader
    ) -> None:
        """The role is read from the database, never from a claim the holder controls."""
        settings = app.state.settings
        me = (await client.get("/auth/me", headers=alice.headers)).json()
        forged = jwt.encode(
            {
                "sub": me["id"],
                "type": "access",
                "is_admin": True,
                "exp": datetime.now(UTC) + timedelta(minutes=5),
                "iat": datetime.now(UTC),
                "jti": "forged",
            },
            settings.secret_key,
            algorithm=settings.algorithm,
        )
        response = await client.get(
            "/admin/withdrawals", headers={"Authorization": f"Bearer {forged}"}
        )
        assert response.status_code == 403


class TestSuspendedAccountsAreLockedOut:
    async def test_a_suspended_admin_cannot_manage_accounts(
        self, client: httpx.AsyncClient, app, alice: Trader, bob: Trader
    ) -> None:
        await promote(app, alice)
        await suspend(app, alice.email)

        response = await client.get("/admin/withdrawals", headers=alice.headers)
        assert response.status_code == 403
        assert "suspended" in response.json()["detail"]

    async def test_a_suspended_trader_cannot_trade(
        self, client: httpx.AsyncClient, app, alice: Trader
    ) -> None:
        await suspend(app, alice.email)
        assert (await alice.place()).status_code == 403
        assert (await client.get("/positions", headers=alice.headers)).status_code == 403


class TestTokenValidation:
    async def test_an_expired_token_is_refused(
        self, client: httpx.AsyncClient, app, alice: Trader
    ) -> None:
        settings = app.state.settings
        me = (await client.get("/auth/me", headers=alice.headers)).json()
        expired = jwt.encode(
            {
                "sub": me["id"],
                "type": "access",
                "exp": datetime.now(UTC) - timedelta(seconds=5),
                "iat": datetime.now(UTC) - timedelta(hours=1),
                "jti": "expired",
            },
            settings.secret_key,
            algorithm=settings.algorithm,
        )
        response = await client.get("/orders", headers={"Authorization": f"Bearer {expired}"})
        assert response.status_code == 401
        assert response.json()["detail"] == "token has expired"

    async def test_a_token_signed_with_another_key_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        forged = jwt.encode(
            {
                "sub": "someone",
                "type": "access",
                "exp": datetime.now(UTC) + timedelta(minutes=5),
                "jti": "forged",
            },
            "a-different-key-that-is-long-enough-for-hs256",
            algorithm="HS256",
        )
        response = await client.get("/orders", headers={"Authorization": f"Bearer {forged}"})
        assert response.status_code == 401

    async def test_a_refresh_token_is_not_accepted_on_a_protected_route(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.get("/orders", headers={"Authorization": f"Bearer {alice.refresh}"})
        assert response.status_code == 401


class TestIdentifierSwapping:
    async def test_an_order_id_from_another_account_cannot_be_cancelled(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        response = await client.delete(f"/orders/{placed.json()['id']}", headers=bob.headers)
        assert response.status_code == 404

    async def test_an_account_id_in_the_body_cannot_be_swapped_for_trading(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        bob.account_id = alice.account_id
        assert (await bob.place()).status_code == 404
        assert (
            await client.post(
                f"/positions/{alice.symbol}/close",
                headers=bob.headers,
                json={"account_id": alice.account_id},
            )
        ).status_code == 404

    async def test_a_withdrawal_cannot_be_requested_against_another_account(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.post(
            f"/accounts/{alice.account_id}/withdrawals",
            headers={**bob.headers, "Idempotency-Key": "swap-key-0001"},
            json={"amount": "10", "reason": "trying another users account"},
        )
        assert response.status_code == 404

    async def test_a_deposit_cannot_be_requested_against_another_account(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.post(
            f"/accounts/{alice.account_id}/deposits",
            headers={**bob.headers, "Idempotency-Key": "swap-key-0002"},
            json={"amount": "10", "reason": "trying another users account"},
        )
        assert response.status_code == 404

    async def test_another_users_request_cannot_be_approved_by_a_non_admin(
        self, client: httpx.AsyncClient, app, alice: Trader, bob: Trader
    ) -> None:
        request = await client.post(
            f"/accounts/{alice.account_id}/withdrawals",
            headers={**alice.headers, "Idempotency-Key": "isolation-key-01"},
            json={"amount": "100", "reason": "isolation test"},
        )
        request_id = request.json()["request_id"]

        response = await client.post(
            f"/admin/withdrawals/{request_id}/approve",
            headers=bob.headers,
            json={"reason": "not mine to approve"},
        )
        assert response.status_code == 403

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert balances["cash"] == "100000", "nothing moved"

    async def test_an_admin_operation_is_audited_with_the_actor(
        self, client: httpx.AsyncClient, app, alice: Trader, bob: Trader
    ) -> None:
        admin_id = await promote(app, bob)
        response = await client.post(
            f"/admin/accounts/{alice.account_id}/adjustments",
            headers={**bob.headers, "Idempotency-Key": "audit-key-0001"},
            json={"amount": "25", "direction": "CREDIT", "reason": "audited credit"},
        )
        assert response.status_code == 201, response.text

        listed = await client.get(
            f"/admin/accounts/{alice.account_id}/adjustments", headers=bob.headers
        )
        rows = listed.json()
        assert rows[0]["actor_user_id"] == admin_id
        assert rows[0]["reason"] == "audited credit"
        assert rows[0]["amount"] == "25"

    async def test_a_created_at_value_is_a_number_not_a_string(
        self, client: httpx.AsyncClient, app, alice: Trader, bob: Trader
    ) -> None:
        """Timestamps are integers, money is a string; mixing them breaks clients."""
        await promote(app, bob)
        response = await client.post(
            f"/admin/accounts/{alice.account_id}/adjustments",
            headers={**bob.headers, "Idempotency-Key": "audit-key-0002"},
            json={"amount": "5", "direction": "CREDIT", "reason": "type check"},
        )
        body = response.json()
        assert isinstance(body["created_at_ns"], int)
        assert isinstance(body["amount"], str)
        assert time.time() > 0
