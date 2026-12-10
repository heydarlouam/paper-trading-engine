"""The options endpoints, over the real application.

These assert the *wiring* rather than the mathematics -- the pricing itself is covered
exhaustively in ``tests/unit/test_options_pricing.py``, and repeating it here would only
make the API tests slow. What matters at this layer is that money crosses as exact
decimal strings, that a bad input is a 422 rather than a 500, and that a chain cannot be
priced without a spot.
"""

from __future__ import annotations

import httpx

from tests.integration.conftest import ASK, BID, MID, Trader


class TestTheChain:
    async def test_a_chain_needs_a_spot_before_it_can_be_priced(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """No quote yet, so there is nothing to price around. A refusal, not a guess."""
        response = await client.get("/options/chain/BTCUSD", headers=alice.headers)
        assert response.status_code == 422
        assert "cannot be priced without a spot" in response.json()["detail"]

    async def test_it_prices_a_ladder_around_the_money(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        response = await client.get(
            "/options/chain/BTCUSD",
            headers=alice.headers,
            params={"strikes": 2, "expiry_days": 30, "volatility": 0.25},
        )
        assert response.status_code == 200
        body = response.json()

        assert body["spot"] == MID, f"the mid of {BID} / {ASK}"
        assert body["model"] == "black-scholes"
        assert len(body["contracts"]) == 10, "5 strikes x 2 rights"

        strikes = sorted({c["strike"] for c in body["contracts"]}, key=float)
        assert strikes == ["59990", "59995", "60000", "60005", "60010"]

    async def test_money_crosses_as_strings_and_greeks_as_numbers(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The split is deliberate: prices are exact decimals, Greeks are estimates."""
        await alice.quote()
        body = (
            await client.get("/options/chain/BTCUSD", headers=alice.headers, params={"strikes": 1})
        ).json()
        contract = body["contracts"][0]

        assert isinstance(contract["theoretical_price"], str)
        assert isinstance(contract["strike"], str)
        assert isinstance(contract["intrinsic"], str)
        assert isinstance(contract["delta"], float)
        assert isinstance(contract["gamma"], float)

    async def test_the_caveat_travels_with_the_numbers(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """So a value cannot be lifted out of this API without it."""
        await alice.quote()
        body = (await client.get("/options/chain/BTCUSD", headers=alice.headers)).json()
        assert "no options feed" in body["caveat"]

    async def test_a_call_and_a_put_at_the_money_have_opposing_deltas(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        body = (
            await client.get("/options/chain/BTCUSD", headers=alice.headers, params={"strikes": 1})
        ).json()
        by_key = {(c["strike"], c["right"]): c for c in body["contracts"]}

        assert by_key[("60000", "CALL")]["delta"] > 0
        assert by_key[("60000", "PUT")]["delta"] < 0

    async def test_the_lattice_can_be_requested_instead(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        body = (
            await client.get(
                "/options/chain/BTCUSD",
                headers=alice.headers,
                params={"strikes": 1, "american": "true", "steps": 51},
            )
        ).json()

        assert body["model"] == "binomial"
        # No dividend and a zero rate, so early exercise is worth nothing on either
        # side -- and the response reports that rather than leaving it to be assumed.
        # Not exactly 0.0: it is a difference of two floating-point lattice sums, so
        # what the theory promises is that it vanishes into rounding, which is a
        # different claim from bitwise equality.
        assert all(abs(c["early_exercise_premium"]) < 1e-9 for c in body["contracts"])

    async def test_an_unknown_symbol_is_a_404(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.get("/options/chain/NOSUCH", headers=alice.headers)
        assert response.status_code == 404

    async def test_it_requires_authentication(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/options/chain/BTCUSD")).status_code == 401


class TestASingleContract:
    async def test_it_prices_by_occ_symbol(self, client: httpx.AsyncClient, alice: Trader) -> None:
        await alice.quote()
        response = await client.get("/options/quote/BTCUSD301220C60000000", headers=alice.headers)
        assert response.status_code == 200
        body = response.json()

        assert body["symbol"] == "BTCUSD301220C60000000"
        assert body["strike"] == "60000"
        assert body["right"] == "CALL"
        assert body["multiplier"] == 100

    async def test_an_in_the_money_call_reports_its_intrinsic_value(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        body = (
            await client.get("/options/quote/BTCUSD301220C59000000", headers=alice.headers)
        ).json()
        assert body["intrinsic"] == "1000", "spot 60000 less the 59000 strike"

    async def test_a_malformed_symbol_is_a_422(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.get("/options/quote/NOTASYMBOL", headers=alice.headers)
        assert response.status_code == 422


class TestImpliedVolatility:
    async def test_it_inverts_a_price_the_chain_produced(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Round trip through the API: price at 25% vol, solve, get 25% back."""
        await alice.quote()
        quoted = (
            await client.get(
                "/options/quote/BTCUSD301220C60000000",
                headers=alice.headers,
                params={"volatility": 0.25},
            )
        ).json()

        response = await client.post(
            "/options/implied-volatility",
            headers=alice.headers,
            json={
                "symbol": "BTCUSD301220C60000000",
                "market_price": quoted["theoretical_price"],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert abs(body["implied_volatility"] - 0.25) < 1e-4
        assert body["converged"]

    async def test_a_price_above_the_underlying_is_a_422_not_a_500(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Bad data, not a server failure -- and the message says which."""
        await alice.quote()
        response = await client.post(
            "/options/implied-volatility",
            headers=alice.headers,
            json={"symbol": "BTCUSD301220C60000000", "market_price": "999999"},
        )
        assert response.status_code == 422
        assert "ceiling" in response.json()["detail"]

    async def test_a_price_at_the_floor_with_no_intrinsic_value_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The fabricated-number trap, refused at the API too."""
        await alice.quote()
        response = await client.post(
            "/options/implied-volatility",
            headers=alice.headers,
            json={"symbol": "BTCUSD301220C89990000", "market_price": "0", "spot": "60000"},
        )
        assert response.status_code == 422
        assert "indeterminate" in response.json()["detail"]

    async def test_the_spot_can_be_supplied_instead_of_taken_from_the_engine(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/options/implied-volatility",
            headers=alice.headers,
            json={
                "symbol": "BTCUSD301220C60000000",
                "market_price": "20",
                "spot": "60000",
            },
        )
        assert response.status_code == 200
        assert response.json()["spot"] == "60000"

    async def test_a_price_as_a_json_number_is_rejected(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Money crosses as a string. A float here would undo the whole discipline."""
        response = await client.post(
            "/options/implied-volatility",
            headers=alice.headers,
            json={"symbol": "BTCUSD301220C60000000", "market_price": 12.34, "spot": "60000"},
        )
        assert response.status_code == 422
