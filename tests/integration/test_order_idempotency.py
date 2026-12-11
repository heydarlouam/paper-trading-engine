"""``POST /orders`` with an ``Idempotency-Key``: a repeated request never executes twice.

The key is what makes a retry safe. Without one, every request is a new order, and these
tests pin that too, so the header stays optional for existing clients.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.integration.conftest import LOT, Trader

KEY = "retry-key-0001"


async def _cash(client: httpx.AsyncClient, trader: Trader) -> str:
    balances = (
        await client.get(f"/accounts/{trader.account_id}/balances", headers=trader.headers)
    ).json()
    return str(balances["cash"])


class TestReplay:
    async def test_a_retry_with_the_same_key_returns_the_same_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        first = await client.post(
            "/orders",
            headers={**alice.headers, "Idempotency-Key": KEY},
            json={
                "account_id": alice.account_id,
                "symbol": alice.symbol,
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": LOT,
            },
        )
        retry = await client.post(
            "/orders",
            headers={**alice.headers, "Idempotency-Key": KEY},
            json={
                "account_id": alice.account_id,
                "symbol": alice.symbol,
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": LOT,
            },
        )
        assert first.status_code == 201
        assert retry.status_code == 201
        assert retry.json()["id"] == first.json()["id"]

        orders = (await client.get("/orders", headers=alice.headers)).json()
        assert len(orders) == 1, "the retry must not create a second order"

    async def test_a_retry_after_the_fill_does_not_fill_or_charge_again(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        body = {
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": LOT,
        }
        headers = {**alice.headers, "Idempotency-Key": KEY}
        await client.post("/orders", headers=headers, json=body)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        fills_before = (await client.get("/orders/fills", headers=alice.headers)).json()
        cash_before = await _cash(client, alice)

        retry = await client.post("/orders", headers=headers, json=body)
        assert retry.status_code == 201
        assert retry.json()["status"] == "FILLED"

        fills_after = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert len(fills_after) == len(fills_before) == 1
        assert fills_after[0]["fees"] == fills_before[0]["fees"]
        assert await _cash(client, alice) == cash_before

    async def test_a_retry_with_a_different_quantity_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        headers = {**alice.headers, "Idempotency-Key": KEY}
        base = {
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
        }
        await client.post("/orders", headers=headers, json={**base, "quantity": LOT})
        changed = await client.post("/orders", headers=headers, json={**base, "quantity": "0.2"})
        assert changed.status_code == 409
        assert "different order" in changed.json()["detail"]
        assert len((await client.get("/orders", headers=alice.headers)).json()) == 1

    async def test_equal_quantities_written_differently_are_the_same_request(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        headers = {**alice.headers, "Idempotency-Key": KEY}
        base = {
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
        }
        first = await client.post("/orders", headers=headers, json={**base, "quantity": "0.10"})
        again = await client.post("/orders", headers=headers, json={**base, "quantity": "0.1"})
        assert again.status_code == 201
        assert again.json()["id"] == first.json()["id"]


class TestConcurrency:
    async def test_identical_requests_racing_produce_exactly_one_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The duplicate check runs inside the single writer, so the race has one winner."""
        body = {
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": LOT,
        }
        headers = {**alice.headers, "Idempotency-Key": KEY}
        responses = await asyncio.gather(
            *(client.post("/orders", headers=headers, json=body) for _ in range(6))
        )
        assert {r.status_code for r in responses} == {201}
        assert len({r.json()["id"] for r in responses}) == 1
        assert len((await client.get("/orders", headers=alice.headers)).json()) == 1


class TestScoping:
    async def test_the_same_key_for_two_accounts_names_two_orders(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        """A key is scoped to its account. Another trader's key cannot collide with yours."""
        body = {"side": "BUY", "order_type": "MARKET", "quantity": LOT, "symbol": alice.symbol}
        a = await client.post(
            "/orders",
            headers={**alice.headers, "Idempotency-Key": KEY},
            json={**body, "account_id": alice.account_id},
        )
        b = await client.post(
            "/orders",
            headers={**bob.headers, "Idempotency-Key": KEY},
            json={**body, "account_id": bob.account_id},
        )
        assert a.status_code == 201 and b.status_code == 201
        assert a.json()["id"] != b.json()["id"]

    async def test_bob_cannot_replay_alices_order_with_her_key(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        body = {"side": "BUY", "order_type": "MARKET", "quantity": LOT, "symbol": alice.symbol}
        await client.post(
            "/orders",
            headers={**alice.headers, "Idempotency-Key": KEY},
            json={**body, "account_id": alice.account_id},
        )
        response = await client.post(
            "/orders",
            headers={**bob.headers, "Idempotency-Key": KEY},
            json={**body, "account_id": alice.account_id},
        )
        assert response.status_code == 404  # not yours: the account is not visible to Bob


class TestRefusals:
    async def test_a_refused_request_records_nothing_so_its_key_can_be_reused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """A 422 means the order never happened. A retry is a fresh attempt, not a replay."""
        body = {
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": "1000000",
        }
        headers = {**alice.headers, "Idempotency-Key": KEY}
        first = await client.post("/orders", headers=headers, json=body)
        assert first.status_code == 422
        again = await client.post("/orders", headers=headers, json=body)
        assert again.status_code == 422
        assert (await client.get("/orders", headers=alice.headers)).json() == []

    async def test_a_key_shorter_than_eight_characters_is_rejected_at_the_edge(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/orders",
            headers={**alice.headers, "Idempotency-Key": "short"},
            json={
                "account_id": alice.account_id,
                "symbol": alice.symbol,
                "side": "BUY",
                "order_type": "MARKET",
                "quantity": LOT,
            },
        )
        assert response.status_code == 422


class TestOptional:
    async def test_without_a_key_two_identical_requests_are_two_orders(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The header is optional, so existing clients keep their current behaviour."""
        first = await alice.place()
        second = await alice.place()
        assert first.json()["id"] != second.json()["id"]


@pytest.mark.parametrize("key", ["", "x" * 97])
async def test_empty_or_oversized_keys_are_refused(
    client: httpx.AsyncClient, alice: Trader, key: str
) -> None:
    response = await client.post(
        "/orders",
        headers={**alice.headers, "Idempotency-Key": key},
        json={
            "account_id": alice.account_id,
            "symbol": alice.symbol,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": LOT,
        },
    )
    assert response.status_code == 422
