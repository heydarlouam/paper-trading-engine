"""CFD API acceptance: customer orders execute only against external market quotes."""

from __future__ import annotations

from decimal import Decimal

import httpx

from tests.integration.conftest import LOT, SYMBOL, Trader


async def rest_limit(trader: Trader, side: str, price: str, quantity: str) -> httpx.Response:
    return await trader.place(
        side=side, order_type="LIMIT", limit_price=price, quantity=quantity, time_in_force="GTC"
    )


async def cash_balance(client: httpx.AsyncClient, trader: Trader) -> str:
    response = await client.get(f"/accounts/{trader.account_id}/balances", headers=trader.headers)
    response.raise_for_status()
    return response.json()["cash"]


class TestExternalLiquidityOnly:
    async def test_market_order_waits_for_an_executable_quote(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        submitted = await alice.place(side="BUY", order_type="MARKET", quantity=LOT)
        assert submitted.status_code == 201
        order_id = submitted.json()["id"]

        pending = (
            await client.get(f"/orders/{order_id}", headers=alice.headers)
        ).json()
        assert pending["status"] == "PENDING"
        assert (await client.get("/orders/fills", headers=alice.headers)).json() == []

        quote = await alice.quote(
            bid="60110", ask="60120", bid_size="0.50", ask_size="0.50"
        )
        assert quote.status_code == 202

        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert len(fills) == 1
        assert fills[0]["order_id"] == order_id
        assert fills[0]["side"] == "BUY"
        assert Decimal(fills[0]["price"]) >= Decimal("60120")

        filled = (
            await client.get(f"/orders/{order_id}", headers=alice.headers)
        ).json()
        assert filled["status"] == "FILLED"

    async def test_accounts_never_match_each_others_resting_orders(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        maker_cash_before = await cash_balance(client, maker)
        taker_cash_before = await cash_balance(client, taker)

        maker_order = await rest_limit(maker, "SELL", "60100", "0.50")
        taker_order = await rest_limit(taker, "BUY", "60200", "0.50")
        assert maker_order.status_code == 201
        assert taker_order.status_code == 201

        maker_order_id = maker_order.json()["id"]
        taker_order_id = taker_order.json()["id"]
        maker_state = (await client.get(f"/orders/{maker_order_id}", headers=maker.headers)).json()
        taker_state = (await client.get(f"/orders/{taker_order_id}", headers=taker.headers)).json()

        assert maker_state["status"] == "PENDING"
        assert taker_state["status"] == "PENDING"
        assert (await client.get("/orders/fills", headers=maker.headers)).json() == []
        assert (await client.get("/orders/fills", headers=taker.headers)).json() == []
        assert await cash_balance(client, maker) == maker_cash_before
        assert await cash_balance(client, taker) == taker_cash_before

        book = (await client.get(f"/market/book/{SYMBOL}")).json()
        assert book["bids"] == []
        assert book["asks"] == []

    async def test_each_account_fills_against_the_external_bid_or_ask(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        seller_order = await rest_limit(maker, "SELL", "59000", "0.50")
        buyer_order = await rest_limit(taker, "BUY", "60200", "0.50")
        assert seller_order.status_code == 201
        assert buyer_order.status_code == 201

        assert (await client.get("/orders/fills", headers=maker.headers)).json() == []
        assert (await client.get("/orders/fills", headers=taker.headers)).json() == []

        quote = await maker.quote(bid="60110", ask="60120", bid_size="0.50", ask_size="0.50")
        assert quote.status_code == 202

        seller_fills = (await client.get("/orders/fills", headers=maker.headers)).json()
        buyer_fills = (await client.get("/orders/fills", headers=taker.headers)).json()
        assert len(seller_fills) == 1
        assert len(buyer_fills) == 1
        assert seller_fills[0]["side"] == "SELL"
        assert buyer_fills[0]["side"] == "BUY"
        assert seller_fills[0]["quantity"] == "0.5"
        assert buyer_fills[0]["quantity"] == "0.5"

        seller_price = Decimal(seller_fills[0]["price"])
        buyer_price = Decimal(buyer_fills[0]["price"])
        assert seller_price <= Decimal("60110")
        assert buyer_price >= Decimal("60120")
        assert seller_price < buyer_price
