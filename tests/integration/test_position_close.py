"""Closing a position, in full and in part, over the real application.

A close is an ordinary opposite-side market order, so the interesting assertions are
the accounting ones: the far touch is taken, commission is charged on the closed
volume, the realized PnL matches the fills, and the maintenance requirement falls with
the position. Prices are read from the fills the API reports rather than assumed, so a
change in the slippage model cannot silently invalidate the arithmetic here.
"""

from __future__ import annotations

from decimal import Decimal

import httpx

from tests.integration.conftest import LOT, SYMBOL, Trader


async def open_long(trader: Trader, client: httpx.AsyncClient, lots: str = "0.5") -> None:
    """Buy ``lots`` and let the next quote fill it."""
    placed = await trader.place(quantity=lots)
    assert placed.status_code == 201, placed.text
    await trader.quote(bid_size="1.00", ask_size="1.00")


async def close(trader: Trader, client: httpx.AsyncClient, **fields: object) -> httpx.Response:
    payload: dict[str, object] = {"account_id": trader.account_id}
    payload.update(fields)
    headers = dict(trader.headers)
    key = fields.pop("idempotency_key", None)
    if key is not None:
        headers["Idempotency-Key"] = str(key)
        payload.pop("idempotency_key", None)
    return await client.post(f"/positions/{trader.symbol}/close", headers=headers, json=payload)


async def position_of(client: httpx.AsyncClient, trader: Trader) -> dict[str, object]:
    rows = (await client.get("/positions", headers=trader.headers)).json()
    return rows[0] if rows else {}


class TestFullClose:
    async def test_a_long_is_closed_at_the_bid_and_the_position_disappears(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        opened = (await client.get("/positions", headers=alice.headers)).json()[0]
        assert opened["quantity"] == "0.5"

        response = await close(alice, client)
        assert response.status_code == 201, response.text
        order = response.json()
        assert order["side"] == "SELL", "a long is closed by selling"
        assert order["quantity"] == "0.5"
        assert order["status"] == "PENDING", "a market order fills on the next quote"

        await alice.quote(bid_size="1.00", ask_size="1.00")
        assert await position_of(client, alice) == {}

        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert [fill["side"] for fill in fills] == ["SELL", "BUY"]
        close_fill = fills[0]  # the fills endpoint lists the newest first
        assert Decimal(close_fill["price"]) < Decimal("59990"), (
            "a sell takes the bid, less slippage"
        )
        # USD 40 per lot, 0.5 lots, charged once on each side.
        assert Decimal(close_fill["fees"]) == Decimal("20")

    async def test_the_realized_pnl_matches_the_two_fills(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        bought, sold = Decimal(fills[1]["price"]), Decimal(fills[0]["price"])
        expected = (sold - bought) * Decimal("0.5")

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert Decimal(balances["realized_pnl"]) == expected

    async def test_commission_is_charged_once_per_side(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert Decimal(balances["fees"]) == Decimal("40"), "20 on the open, 20 on the close"

    async def test_the_ledger_still_balances(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        entries = (
            await client.get(f"/accounts/{alice.account_id}/ledger", headers=alice.headers)
        ).json()
        debits = sum(Decimal(entry["debit"]) for entry in entries)
        credits = sum(Decimal(entry["credit"]) for entry in entries)
        assert debits == credits

    async def test_used_margin_is_released(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        held = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert Decimal(held["used_margin"]) > 0

        await close(alice, client)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        flat = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert flat["used_margin"] == "0"
        assert flat["margin_level_bps"] is None
        assert flat["free_margin"] == flat["equity"]

    async def test_another_user_cannot_close_your_position(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        await open_long(alice, client)
        bob.account_id = alice.account_id
        response = await close(bob, client)
        assert response.status_code == 404, "confirming the position exists would be a leak"
        assert (await client.get("/positions", headers=alice.headers)).json()[0][
            "quantity"
        ] == "0.5"

    async def test_it_needs_authentication(self, client: httpx.AsyncClient, alice: Trader) -> None:
        await open_long(alice, client)
        response = await client.post(
            f"/positions/{SYMBOL}/close", json={"account_id": alice.account_id}
        )
        assert response.status_code == 401


class TestPartialClose:
    async def test_half_the_position_closes_and_half_remains(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        response = await close(alice, client, quantity="0.2")
        assert response.status_code == 201, response.text
        await alice.quote(bid_size="1.00", ask_size="1.00")

        held = await position_of(client, alice)
        assert held["quantity"] == "0.3"
        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert fills[0]["quantity"] == "0.2"

    async def test_the_average_entry_price_is_unchanged(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Realizing part of a position cannot move the cost of the rest of it."""
        await open_long(alice, client)
        before = (await client.get("/positions", headers=alice.headers)).json()[0]

        await close(alice, client, quantity="0.2")
        await alice.quote(bid_size="1.00", ask_size="1.00")

        after = (await client.get("/positions", headers=alice.headers)).json()[0]
        assert after["average_cost"] == before["average_cost"]
        assert after["cost_basis"] != before["cost_basis"], "cost basis follows the quantity"

    async def test_commission_is_charged_on_the_closed_volume_only(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client, quantity="0.2")
        await alice.quote(bid_size="1.00", ask_size="1.00")

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        # 20 to open 0.5 lots, then 8 to close 0.2 of them.
        assert Decimal(balances["fees"]) == Decimal("28")

    async def test_the_realized_pnl_covers_the_closed_volume_only(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client, quantity="0.2")
        await alice.quote(bid_size="1.00", ask_size="1.00")

        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        bought, sold = Decimal(fills[1]["price"]), Decimal(fills[0]["price"])
        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert Decimal(balances["realized_pnl"]) == (sold - bought) * Decimal("0.2")


class TestRefusals:
    async def test_closing_with_no_position_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await close(alice, client)
        assert response.status_code == 409
        assert "no open position" in response.json()["detail"]

    async def test_closing_more_than_is_open_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client, lots="0.1")
        response = await close(alice, client, quantity="0.5")
        assert response.status_code == 422
        assert "exceeds the open position" in response.json()["detail"]

    async def test_a_volume_outside_the_lot_step_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        response = await close(alice, client, quantity="0.155")
        assert response.status_code == 422
        assert "increments" in response.json()["detail"]

    async def test_a_negative_volume_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        response = await close(alice, client, quantity="-0.1")
        assert response.status_code == 422

    async def test_an_unknown_symbol_is_a_404(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/positions/NOPE/close",
            headers=alice.headers,
            json={"account_id": alice.account_id},
        )
        assert response.status_code == 404

    async def test_a_second_close_while_one_is_working_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Two working closes would sell the position twice and open a short."""
        await open_long(alice, client)
        first = await close(alice, client)
        assert first.status_code == 201

        second = await close(alice, client)
        assert second.status_code == 409
        assert "already being closed" in second.json()["detail"]

    async def test_a_close_after_the_position_is_flat_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        await close(alice, client)
        await alice.quote(bid_size="1.00", ask_size="1.00")

        again = await close(alice, client)
        assert again.status_code == 409


class TestRetries:
    async def test_the_same_idempotency_key_returns_the_same_order(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        first = await close(alice, client, idempotency_key="close-request-001")
        assert first.status_code == 201

        retry = await close(alice, client, idempotency_key="close-request-001")
        assert retry.status_code == 201
        assert retry.json()["id"] == first.json()["id"]

        await alice.quote(bid_size="1.00", ask_size="1.00")
        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert [fill["side"] for fill in fills] == ["SELL", "BUY"], "one close, not two"

    async def test_a_different_key_is_a_different_intent(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await open_long(alice, client)
        assert (await close(alice, client, idempotency_key="close-a-001")).status_code == 201
        assert (await close(alice, client, idempotency_key="close-b-001")).status_code == 409


class TestShortClose:
    async def test_a_short_is_closed_by_buying_at_the_ask(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        opened = await alice.place(side="SELL", quantity="0.2")
        assert opened.status_code == 201, opened.text
        await alice.quote(bid_size="1.00", ask_size="1.00")
        assert (await position_of(client, alice))["quantity"] == "-0.2"

        response = await close(alice, client)
        assert response.status_code == 201
        assert response.json()["side"] == "BUY", "a short is closed by buying"

        await alice.quote(bid_size="1.00", ask_size="1.00")
        assert await position_of(client, alice) == {}
        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert Decimal(fills[0]["price"]) > Decimal("60010"), "a buy takes the ask, plus slippage"


class TestHedgeModePositionIdentity:
    async def test_same_symbol_longs_and_shorts_remain_independent(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Two longs and two shorts coexist; closing one ID cannot net another leg."""
        for side, lots in (
            ("BUY", "0.10"),
            ("SELL", "0.20"),
            ("BUY", "0.30"),
            ("SELL", "0.40"),
        ):
            placed = await alice.place(side=side, quantity=lots)
            assert placed.status_code == 201, placed.text
            await alice.quote(bid_size="1.00", ask_size="1.00")

        before = (await client.get("/positions", headers=alice.headers)).json()
        assert {row["quantity"] for row in before} == {"0.1", "0.3", "-0.2", "-0.4"}
        short_to_reduce = next(row for row in before if row["quantity"] == "-0.2")
        untouched_ids = {
            row["position_id"]
            for row in before
            if row["position_id"] != short_to_reduce["position_id"]
        }

        response = await client.post(
            f"/positions/{short_to_reduce['position_id']}/close",
            headers=alice.headers,
            json={"account_id": alice.account_id, "quantity": "0.10"},
        )
        assert response.status_code == 201, response.text
        assert response.json()["side"] == "BUY"
        await alice.quote(bid_size="1.00", ask_size="1.00")

        after = (await client.get("/positions", headers=alice.headers)).json()
        assert {row["quantity"] for row in after} == {"0.1", "0.3", "-0.1", "-0.4"}
        assert untouched_ids <= {row["position_id"] for row in after}


class TestTheLotContract:
    async def test_a_close_uses_standard_lots(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The position quantity and the close volume are the same unit: lots."""
        await open_long(alice, client, lots=LOT)
        order = (await close(alice, client)).json()
        assert order["quantity"] == LOT
