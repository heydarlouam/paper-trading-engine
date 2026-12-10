"""Administrator suspension is immediate and leaves an immutable audit record."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from tengine.persistence.models import User, UserStatusEvent
from tengine.tenancy.scoping import mark_unscoped


async def _promote(app, trader) -> None:
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (await session.execute(select(User).where(User.email == trader.email))).scalar_one()
        user.is_admin = True
        await session.commit()


@pytest.mark.asyncio
async def test_admin_can_suspend_and_reactivate_user_with_audit(app, client, alice, bob) -> None:
    await _promote(app, alice)
    bob_id = (await client.get("/auth/me", headers=bob.headers)).json()["id"]
    suspended = await client.patch(
        f"/admin/users/{bob_id}/status",
        headers={**alice.headers, "Idempotency-Key": "suspend-user-001"},
        json={"is_active": False, "reason": "policy review"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["is_active"] is False
    assert (await client.get("/auth/me", headers=bob.headers)).status_code == 403
    assert (
        await client.post(
            "/auth/login", json={"email": bob.email, "password": "correct horse battery staple"}
        )
    ).status_code == 401

    user_id = suspended.json()["user_id"]
    reactivated = await client.patch(
        f"/admin/users/{user_id}/status",
        headers={**alice.headers, "Idempotency-Key": "reactivate-user-001"},
        json={"is_active": True, "reason": "review completed"},
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["is_active"] is True
    assert (await client.get("/auth/me", headers=bob.headers)).status_code == 200

    async with app.state.session_factory() as session:
        mark_unscoped(session)
        rows = (
            (
                await session.execute(
                    select(UserStatusEvent)
                    .where(UserStatusEvent.target_user_id == user_id)
                    .order_by(UserStatusEvent.created_at_ns)
                )
            )
            .scalars()
            .all()
        )
        assert [row.is_active for row in rows] == [False, True]


@pytest.mark.asyncio
async def test_admin_cannot_suspend_self_or_another_admin(client, app, alice, bob) -> None:
    await _promote(app, alice)
    alice_id = (await client.get("/auth/me", headers=alice.headers)).json()["id"]
    self_change = await client.patch(
        f"/admin/users/{alice_id}/status",
        headers={**alice.headers, "Idempotency-Key": "suspend-self-001"},
        json={"is_active": False, "reason": "self lockout test"},
    )
    assert self_change.status_code == 409
    await _promote(app, bob)
    bob_id = (await client.get("/auth/me", headers=bob.headers)).json()["id"]
    admin_change = await client.patch(
        f"/admin/users/{bob_id}/status",
        headers={**alice.headers, "Idempotency-Key": "suspend-admin-001"},
        json={"is_active": False, "reason": "admin lockout test"},
    )
    assert admin_change.status_code == 409


@pytest.mark.asyncio
async def test_concurrent_retries_of_user_status_change_return_one_audit_event(
    app, client, alice, bob
) -> None:
    await _promote(app, alice)
    bob_id = (await client.get("/auth/me", headers=bob.headers)).json()["id"]

    async def suspend():
        return await client.patch(
            f"/admin/users/{bob_id}/status",
            headers={**alice.headers, "Idempotency-Key": "suspend-concurrent-001"},
            json={"is_active": False, "reason": "same concurrent request"},
        )

    first, second = await asyncio.gather(suspend(), suspend())
    assert first.status_code == second.status_code == 200
    assert first.json()["event_id"] == second.json()["event_id"]

    async with app.state.session_factory() as session:
        mark_unscoped(session)
        rows = (
            (
                await session.execute(
                    select(UserStatusEvent).where(
                        UserStatusEvent.target_user_id == bob_id,
                        UserStatusEvent.idempotency_key.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
