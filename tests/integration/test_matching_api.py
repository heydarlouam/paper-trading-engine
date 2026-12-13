"""The Phase 7 acceptance path: two users trading with each other, over HTTP.

Phase 3's chain was `order in -> fill -> ledger -> portfolio -> WS push` against a
simulated outside market. This is the same chain with the counterparty replaced by a
second real account, which is the thing a matching engine adds and the thing that
cannot be demonstrated with one user.

Everything goes through the real application: real auth, real engine, real journal,
real database, real double-entry postings on both sides.
"""

from __future__ import annotations

import httpx

from tests.integration.conftest import SYMBOL, Trader


async def rest_limit(trader: Trader, side: str, price: str, quantity: str) -> httpx.Response:
    return await trader.place(
        side=side, order_type="LIMIT", limit_price=price, quantity=quantity, time_in_force="GTC"
    )


class TestTwoUsersCross:
    async def test_a_resting_order_is_hit_by_another_account(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        """The acceptance criterion. No quote is ever pushed -- the only liquidity in
        this test is the maker, which is exactly what makes it a matching-engine test."""
        await rest_limit(maker, "SELL", "60100", "0.50")
        crossing = await rest_limit(taker, "BUY", "60200", "0.50")
        assert crossing.status_code == 201

        maker_fills = (await client.get("/orders/fills", headers=maker.headers)).json()
        taker_fills = (await client.get("/orders/fills", headers=taker.headers)).json()

        assert [(f["side"], f["price"], f["quantity"]) for f in maker_fills] == [
            ("SELL", "60100", "0.5")
        ]
        assert [(f["side"], f["price"], f["quantity"]) for f in taker_fills] == [
            ("BUY", "60100", "0.5")
        ]

    async def test_the_taker_pays_the_makers_price(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        """The taker bid 60200 and paid 60100 -- price improvement, the return on resting."""
        await rest_limit(maker, "SELL", "60100", "0.50")
        await rest_limit(taker, "BUY", "60200", "0.50")

        fills = (await client.get("/orders/fills", headers=taker.headers)).json()
        assert fills[0]["price"] == "60100"

    async def test_cash_moves_from_one_account_to_the_other(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        """Both sides post to the same ledger, so the money has to arrive where it left.

        0.50 lots at 60100 is 30,050: the taker is down exactly that and the maker is up
        exactly that, less the 20 commission on each side. A discrepancy here would be money
        created between two accounts of one double-entry system.
        """
        await rest_limit(maker, "SELL", "60100", "0.50")
        await rest_limit(taker, "BUY", "60200", "0.50")

        maker_cash = (
            await client.get(f"/accounts/{maker.account_id}/balances", headers=maker.headers)
        ).json()["cash"]
        taker_cash = (
            await client.get(f"/accounts/{taker.account_id}/balances", headers=taker.headers)
        ).json()["cash"]

        # USD 40 per standard lot per side is 20 for 0.50 lots, charged on each fill.
        assert maker_cash == "130030"
        assert taker_cash == "69930"

    async def test_both_positions_are_recorded(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        """The maker is short what the taker is long: the trade nets to zero system-wide."""
        await rest_limit(maker, "SELL", "60100", "0.50")
        await rest_limit(taker, "BUY", "60200", "0.50")

        maker_positions = (await client.get("/positions", headers=maker.headers)).json()
        taker_positions = (await client.get("/positions", headers=taker.headers)).json()

        assert maker_positions[0]["quantity"] == "-0.5"
        assert taker_positions[0]["quantity"] == "0.5"

    async def test_an_account_does_not_cross_with_itself(
        self, client: httpx.AsyncClient, maker: Trader
    ) -> None:
        """A wash trade would show as two fills, two postings, and no economic change."""
        await rest_limit(maker, "SELL", "60100", "0.50")
        await rest_limit(maker, "BUY", "60200", "0.50")

        assert (await client.get("/orders/fills", headers=maker.headers)).json() == []

    async def test_a_partial_cross_leaves_the_rest_working(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        await rest_limit(maker, "SELL", "60100", "0.20")
        placed = (await rest_limit(taker, "BUY", "60200", "0.50")).json()

        order = (await client.get(f"/orders/{placed['id']}", headers=taker.headers)).json()
        assert order["status"] == "PARTIALLY_FILLED"
        assert order["filled_quantity"] == "0.2"


class TestTheBookEndpoint:
    async def test_it_shows_resting_liquidity(
        self, client: httpx.AsyncClient, maker: Trader, taker: Trader
    ) -> None:
        """The endpoint that makes the matching engine visible: without it a cross looks
        exactly like a fill from the outside market."""
        await rest_limit(maker, "BUY", "59900", "0.10")
        await rest_limit(taker, "BUY", "59900", "0.15")
        await rest_limit(maker, "SELL", "60100", "0.05")

        book = (await client.get(f"/market/book/{SYMBOL}")).json()
        assert book["bids"] == [{"price": "59900", "quantity": "0.25", "orders": 2}]
        assert book["asks"] == [{"price": "60100", "quantity": "0.05", "orders": 1}]

    async def test_it_is_public(self, client: httpx.AsyncClient, maker: Trader) -> None:
        """Depth is public at every venue. Identities are not, which is why a level
        carries a count and nothing else."""
        await rest_limit(maker, "BUY", "59900", "0.10")

        response = await client.get(f"/market/book/{SYMBOL}")
        assert response.status_code == 200
        assert "account" not in response.text

    async def test_it_carries_the_outside_quote_separately(
        self, client: httpx.AsyncClient, maker: Trader
    ) -> None:
        """Two liquidity sources, deliberately not merged into one ladder."""
        await maker.quote(bid="59990", ask="60010")
        await rest_limit(maker, "BUY", "59900", "0.10")

        book = (await client.get(f"/market/book/{SYMBOL}")).json()
        assert book["quote_bid"] == "59990"
        assert book["quote_ask"] == "60010"
        assert book["reference"] == "60000"
        assert [level["price"] for level in book["bids"]] == ["59900"]

    async def test_an_unknown_symbol_is_a_404(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/market/book/NOPE")).status_code == 404

    async def test_an_empty_book_is_empty_rather_than_missing(
        self, client: httpx.AsyncClient
    ) -> None:
        book = (await client.get(f"/market/book/{SYMBOL}")).json()
        assert book == {
            "symbol": SYMBOL,
            "bids": [],
            "asks": [],
            "quote_bid": None,
            "quote_ask": None,
            "quote_bid_size": None,
            "quote_ask_size": None,
            "quote_ts_ns": None,
            "last_trade": None,
            "reference": None,
            "index_price": None,
            "index_ts_ns": None,
            "mark_price": None,
            "mark_ts_ns": None,
            "mark_index_price": None,
            "mark_premium_bps": None,
        }
