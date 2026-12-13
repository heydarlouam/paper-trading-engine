"""Idempotency across a restart, and the path where the projection has not caught up.

A restart is the case a retry most often meets: the client timed out, the process was
bounced, and the same key arrives at a fresh process. The guarantee must hold there, and it
must hold without the engine having seen the first request in this process.
"""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import delete

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.api.routers.orders import OrderRepository
from tengine.core.events import OrderId
from tengine.persistence import models
from tengine.persistence.session import session_scope
from tengine.tenancy.scoping import mark_unscoped
from tests.integration.conftest import LOT, Trader

KEY = "restart-key-0001"


def _body(trader: Trader) -> dict[str, object]:
    return {
        "account_id": trader.account_id,
        "symbol": trader.symbol,
        "side": "BUY",
        "order_type": "LIMIT",
        "quantity": LOT,
        "limit_price": "1",  # far from the market, so it rests and stays working
        "time_in_force": "GTC",
    }


async def _session(settings: Settings):  # type: ignore[no-untyped-def]
    app = create_app(settings)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    client = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    return app, lifespan, client


async def _close(lifespan, client: httpx.AsyncClient) -> None:  # type: ignore[no-untyped-def]
    await client.aclose()
    await lifespan.__aexit__(None, None, None)


class TestAfterRestart:
    async def test_the_engine_rebuilds_its_memory_of_the_key_from_the_journal(
        self, settings: Settings
    ) -> None:
        _, life1, client1 = await _session(settings)
        trader = Trader(client1, "restart@example.com")
        await trader.register()
        first = await client1.post(
            "/orders", headers={**trader.headers, "Idempotency-Key": KEY}, json=_body(trader)
        )
        assert first.status_code == 201
        order_id = first.json()["id"]
        await _close(life1, client1)

        app2, life2, client2 = await _session(settings)
        try:
            assert app2.state.runner.engine.knows_order(OrderId(order_id)), (
                "the journal replay must restore the engine's record of every accepted id"
            )
        finally:
            await _close(life2, client2)

    async def test_a_retry_after_restart_returns_the_first_order_and_adds_nothing(
        self, settings: Settings
    ) -> None:
        _, life1, client1 = await _session(settings)
        trader = Trader(client1, "restart2@example.com")
        await trader.register()
        headers_before = {**trader.headers, "Idempotency-Key": KEY}
        first = await client1.post("/orders", headers=headers_before, json=_body(trader))
        order_id = first.json()["id"]
        await _close(life1, client1)

        _, life2, client2 = await _session(settings)
        try:
            retry = await client2.post(
                "/orders",
                headers={**trader.headers, "Idempotency-Key": KEY},
                json=_body(trader),
            )
            assert retry.status_code == 201
            assert retry.json()["id"] == order_id
            orders = (await client2.get("/orders", headers=trader.headers)).json()
            assert len(orders) == 1
        finally:
            await _close(life2, client2)

    async def test_a_retry_after_restart_is_refused_by_the_writer_when_the_projection_is_missing(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The durable path: the handler finds nothing in the database, so the writer decides.

        After a restart the engine knows the key from the journal. The writer must refuse the
        duplicate even though the projection has not been consulted, and the handler must
        report that honestly rather than submitting again.
        """
        _, life1, client1 = await _session(settings)
        trader = Trader(client1, "restart3@example.com")
        await trader.register()
        await client1.post(
            "/orders", headers={**trader.headers, "Idempotency-Key": KEY}, json=_body(trader)
        )
        await _close(life1, client1)

        _, life2, client2 = await _session(settings)
        try:

            async def no_projection(self, order_id: str):  # type: ignore[no-untyped-def]
                return None

            monkeypatch.setattr(OrderRepository, "by_id", no_projection)
            retry = await client2.post(
                "/orders",
                headers={**trader.headers, "Idempotency-Key": KEY},
                json=_body(trader),
            )
            assert retry.status_code == 503
            assert retry.headers["retry-after"] == "1"
            assert "ORDER_PROJECTION_PENDING" in retry.json()["detail"]
            monkeypatch.undo()
            orders = (await client2.get("/orders", headers=trader.headers)).json()
            assert len(orders) == 1, "the duplicate must not have been journalled"
        finally:
            await _close(life2, client2)


    async def test_startup_rebuilds_a_projection_left_behind_by_a_crash(
        self, settings: Settings
    ) -> None:
        """A committed fill must be visible after restart even if its SQL row was lost."""
        app1, life1, client1 = await _session(settings)
        trader = Trader(client1, "projection-recovery@example.com")
        await trader.register()
        placed = await client1.post(
            "/orders",
            headers={**trader.headers, "Idempotency-Key": "projection-recovery-0001"},
            json={
                "account_id": trader.account_id,
                "symbol": trader.symbol,
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": LOT,
            },
        )
        assert placed.status_code == 201
        quoted = await trader.quote(bid_size=LOT, ask_size=LOT)
        assert quoted.status_code == 202
        before = (await client1.get("/orders/fills", headers=trader.headers)).json()
        assert len(before) == 1

        # Model the SQL projection transaction being lost after the durable journal write.
        async with session_scope(app1.state.session_factory) as session:
            mark_unscoped(session)
            await session.execute(
                delete(models.Fill).where(models.Fill.account_id == trader.account_id)
            )
        await _close(life1, client1)

        _app2, life2, client2 = await _session(settings)
        try:
            after = (await client2.get("/orders/fills", headers=trader.headers)).json()
            assert len(after) == 1
            assert after[0]["id"] == before[0]["id"]
            balances = (
                await client2.get(
                    f"/accounts/{trader.account_id}/balances", headers=trader.headers
                )
            ).json()
            assert balances
        finally:
            await _close(life2, client2)


class TestProjectionLagWithoutRestart:
    async def test_an_accepted_order_that_is_not_yet_visible_answers_409_on_retry(
        self, client: httpx.AsyncClient, alice: Trader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first request is accepted but unrecorded, so it reports 500. A retry must not
        submit again: the writer knows the id, and the handler says the order is still being
        recorded, so the client retries the same key later instead of adding an order.
        """

        async def no_projection(self, order_id: str):  # type: ignore[no-untyped-def]
            return None

        monkeypatch.setattr(OrderRepository, "by_id", no_projection)
        headers = {**alice.headers, "Idempotency-Key": "lag-key-000001"}
        first = await client.post("/orders", headers=headers, json=_body(alice))
        assert first.status_code == 500
        retry = await client.post("/orders", headers=headers, json=_body(alice))
        assert retry.status_code == 503
        assert retry.headers["retry-after"] == "1"
        assert "ORDER_PROJECTION_PENDING" in retry.json()["detail"]
        monkeypatch.undo()
        orders = (await client.get("/orders", headers=alice.headers)).json()
        assert len(orders) == 1


class TestFilledOrderAcrossRestart:
    """A filled order, its fee and the balance are not touched by a retry after restart.

    The strongest version of the guarantee: the first attempt has already traded and been
    charged. Only then does the process restart and the same key arrive.
    """

    async def test_a_retry_after_fill_and_restart_changes_no_order_fill_fee_or_balance(
        self, settings: Settings
    ) -> None:
        from decimal import Decimal

        market = {
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": LOT,
        }

        _, life1, client1 = await _session(settings)
        trader = Trader(client1, "filled-restart@example.com")
        await trader.register()
        body = {"account_id": trader.account_id, "symbol": trader.symbol, **market}
        headers = {**trader.headers, "Idempotency-Key": "filled-restart-0001"}

        first = await client1.post("/orders", headers=headers, json=body)
        assert first.status_code == 201
        order_id = first.json()["id"]
        await trader.quote(bid_size="1.00", ask_size="1.00")

        filled = (await client1.get(f"/orders/{order_id}", headers=trader.headers)).json()
        assert filled["status"] == "FILLED"
        fills_before = (await client1.get("/orders/fills", headers=trader.headers)).json()
        balances_before = (
            await client1.get(f"/accounts/{trader.account_id}/balances", headers=trader.headers)
        ).json()
        assert len(fills_before) == 1
        fee_before = fills_before[0]["fees"]
        # 0.1 lot at USD 40 per lot per side is USD 4.00. Stated, so a fee change is visible.
        assert Decimal(fee_before) == Decimal("4")
        await _close(life1, client1)
        journal_lines_before = settings.journal_path.read_text().splitlines()

        _, life2, client2 = await _session(settings)
        try:
            retry = await client2.post("/orders", headers=headers, json=body)
            assert retry.status_code == 201
            assert retry.json()["id"] == order_id
            assert retry.json()["status"] == "FILLED"

            # The strongest evidence that nothing executed: the journal gained no event.
            # The journal is the only write path to fills, fees and balances.
            await client2.get("/health")
            assert settings.journal_path.read_text().splitlines() == journal_lines_before

            orders = (await client2.get("/orders", headers=trader.headers)).json()
            assert [o["id"] for o in orders] == [order_id], "no second order"

            fills_after = (await client2.get("/orders/fills", headers=trader.headers)).json()
            assert len(fills_after) == 1, "no second fill"
            assert fills_after[0]["id"] == fills_before[0]["id"]
            assert fills_after[0]["fees"] == fee_before, "fee not charged again"

            balances_after = (
                await client2.get(f"/accounts/{trader.account_id}/balances", headers=trader.headers)
            ).json()
            assert balances_after == balances_before, "balance unchanged by the retry"
        finally:
            await _close(life2, client2)
