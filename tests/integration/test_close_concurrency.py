"""Concurrent closes, and the idempotency key that makes a retry safe.

These tests run real concurrent requests: ``asyncio.gather`` sends two HTTP calls into
one application, so the two handlers interleave through the same engine queue and the
same database. Nothing is mocked and nothing is sequenced by hand.

The invariant every test ends with is the one that matters financially: the total volume
closed can never exceed the volume that was open, the position never goes negative, and
the ledger still balances.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx

from tests.integration.conftest import Trader


async def open_long(trader: Trader, lots: str = "0.5", *, symbol: str | None = None) -> None:
    placed = await trader.place(quantity=lots, **({"symbol": symbol} if symbol else {}))
    assert placed.status_code == 201, placed.text
    await trader.quote(symbol=symbol, bid_size="1.00", ask_size="1.00")


async def close(
    trader: Trader,
    client: httpx.AsyncClient,
    *,
    quantity: str | None = None,
    key: str | None = None,
    symbol: str | None = None,
) -> httpx.Response:
    payload: dict[str, object] = {"account_id": trader.account_id}
    if quantity is not None:
        payload["quantity"] = quantity
    headers = dict(trader.headers)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await client.post(
        f"/positions/{symbol or trader.symbol}/close", headers=headers, json=payload
    )


async def heartbeat(trader: Trader, *, bid: str = "59990", ask: str = "60010") -> None:
    """A quote with room for a full lot on both sides."""
    response = await trader.quote(bid=bid, ask=ask, bid_size="1.00", ask_size="1.00")
    assert response.status_code == 202, response.text


async def position_quantity(client: httpx.AsyncClient, trader: Trader) -> Decimal:
    rows = (await client.get("/positions", headers=trader.headers)).json()
    return Decimal(rows[0]["quantity"]) if rows else Decimal(0)


async def closing_orders(client: httpx.AsyncClient, trader: Trader) -> list[dict[str, object]]:
    orders = (await client.get("/orders?open_only=true", headers=trader.headers)).json()
    return [order for order in orders if order["side"] == "SELL"]


async def sell_filled(client: httpx.AsyncClient, trader: Trader) -> Decimal:
    fills = (await client.get("/orders/fills", headers=trader.headers)).json()
    return sum(Decimal(f["quantity"]) for f in fills if f["side"] == "SELL")


async def ledger_balances(client: httpx.AsyncClient, trader: Trader) -> bool:
    entries = (
        await client.get(f"/accounts/{trader.account_id}/ledger", headers=trader.headers)
    ).json()
    return sum(Decimal(e["debit"]) for e in entries) == sum(Decimal(e["credit"]) for e in entries)


class TestTwoClosesAtOnce:
    async def test_two_full_closes_place_one_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        first, second = await asyncio.gather(close(alice, client), close(alice, client))

        assert sorted([first.status_code, second.status_code]) == [201, 409]
        assert len(await closing_orders(client, alice)) == 1
        assert await position_quantity(client, alice) == Decimal("0.5")

    async def test_two_closes_that_together_exceed_the_position(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        small, large = await asyncio.gather(
            close(alice, client, quantity="0.3"), close(alice, client, quantity="0.4")
        )

        assert sorted([small.status_code, large.status_code]) == [201, 409]
        refused = small if small.status_code == 409 else large
        assert "already being closed" in refused.json()["detail"]

        await heartbeat(alice)
        await heartbeat(alice)
        closed = await sell_filled(client, alice)
        assert closed <= Decimal("0.5"), "the position cannot be closed twice"
        assert await position_quantity(client, alice) == Decimal("0.5") - closed
        assert await ledger_balances(client, alice)

    async def test_two_partial_closes_inside_the_position_both_succeed(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        first, second = await asyncio.gather(
            close(alice, client, quantity="0.2"), close(alice, client, quantity="0.2")
        )
        assert [first.status_code, second.status_code] == [201, 201]

        await heartbeat(alice)
        await heartbeat(alice)
        assert await sell_filled(client, alice) == Decimal("0.4")
        assert await position_quantity(client, alice) == Decimal("0.1")

    async def test_a_close_racing_a_fill_never_oversells(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """A quote and a close arrive together: the fill may land before or after."""
        await open_long(alice)
        closing, _quote = await asyncio.gather(close(alice, client), alice.quote())

        assert closing.status_code in (201, 409)
        await heartbeat(alice)
        await heartbeat(alice)

        closed = await sell_filled(client, alice)
        held = await position_quantity(client, alice)
        assert closed <= Decimal("0.5")
        assert held >= 0, "the position must never go negative"
        assert held == Decimal("0.5") - closed
        assert await ledger_balances(client, alice)

    async def test_a_close_racing_a_full_close_leaves_one_close(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        results = await asyncio.gather(
            close(alice, client, key="race-close-0001"),
            close(alice, client, key="race-close-0002"),
        )
        assert sorted(r.status_code for r in results) == [201, 409]

        await heartbeat(alice)
        await heartbeat(alice)
        assert await position_quantity(client, alice) == Decimal(0)
        assert await sell_filled(client, alice) == Decimal("0.5")

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert Decimal(balances["fees"]) == Decimal("40"), "one open and one close"

    async def test_a_retry_after_a_timeout_is_one_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The client gave up waiting and retried; the second call must not trade twice."""
        await open_long(alice)
        first = await close(alice, client, key="timeout-retry-001")
        assert first.status_code == 201

        retry = await close(alice, client, key="timeout-retry-001")
        assert retry.status_code == 201
        assert retry.json()["id"] == first.json()["id"]

        await heartbeat(alice)
        assert await sell_filled(client, alice) == Decimal("0.5")
        assert len(await closing_orders(client, alice)) == 0


class TestIdempotencyKey:
    async def test_the_same_payload_replays(self, client: httpx.AsyncClient, alice: Trader) -> None:
        await open_long(alice)
        first = await close(alice, client, quantity="0.2", key="replay-same-0001")
        again = await close(alice, client, quantity="0.2", key="replay-same-0001")

        assert first.status_code == again.status_code == 201
        assert first.json()["id"] == again.json()["id"]

    async def test_a_different_volume_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        assert (
            await close(alice, client, quantity="0.2", key="replay-size-001")
        ).status_code == 201

        conflict = await close(alice, client, quantity="0.3", key="replay-size-001")
        assert conflict.status_code == 409
        assert "different close request" in conflict.json()["detail"]
        assert len(await closing_orders(client, alice)) == 1, "no second order was placed"

    async def test_a_different_symbol_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        await open_long(alice, lots="0.1", symbol="XAUUSD")
        first = await close(alice, client, quantity="0.2", key="replay-symbol-01")
        assert first.status_code == 201

        conflict = await close(
            alice, client, quantity="0.2", key="replay-symbol-01", symbol="XAUUSD"
        )
        assert conflict.status_code == 409
        assert "different close request" in conflict.json()["detail"]

    async def test_the_same_key_in_another_account_is_independent(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        await open_long(alice)
        await open_long(bob)

        mine = await close(alice, client, key="shared-key-0001")
        theirs = await close(bob, client, key="shared-key-0001")

        assert mine.status_code == theirs.status_code == 201
        assert mine.json()["id"] != theirs.json()["id"]
        assert mine.json()["account_id"] == alice.account_id

        # And the other account's order is not readable, so the key leaks nothing.
        peek = await client.get(f"/orders/{mine.json()['id']}", headers=bob.headers)
        assert peek.status_code == 404

    async def test_two_identical_requests_at_once_return_one_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        first, second = await asyncio.gather(
            close(alice, client, quantity="0.2", key="concurrent-same-1"),
            close(alice, client, quantity="0.2", key="concurrent-same-1"),
        )
        assert first.status_code == second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
        assert len(await closing_orders(client, alice)) == 1

    async def test_two_different_payloads_at_once_leave_one_close(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice)
        first, second = await asyncio.gather(
            close(alice, client, quantity="0.2", key="concurrent-diff-1"),
            close(alice, client, quantity="0.3", key="concurrent-diff-1"),
        )
        assert sorted([first.status_code, second.status_code]) == [201, 409]
        assert len(await closing_orders(client, alice)) == 1

    async def test_a_refused_close_does_not_poison_the_key(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Nothing is recorded for a request that never became an order."""
        refused = await close(alice, client, quantity="0.2", key="poison-key-0001")
        assert refused.status_code == 409
        assert "no open position" in refused.json()["detail"]

        await open_long(alice)
        accepted = await close(alice, client, quantity="0.2", key="poison-key-0001")
        assert accepted.status_code == 201, accepted.text
