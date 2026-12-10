"""The risk, metrics, and leaderboard endpoints."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from tests.integration.conftest import PASSWORD, Trader


async def margin_trader(client: httpx.AsyncClient, email: str) -> Trader:
    """A trader whose account can borrow, so it can actually be margin-called."""
    response = await client.post(
        "/auth/register", json={"email": email, "password": PASSWORD, "mode": "MARGIN"}
    )
    response.raise_for_status()
    trader = Trader(client, email)
    body = response.json()
    trader.access = body["access_token"]
    trader.refresh = body["refresh_token"]
    trader.account_id = (await client.get("/accounts", headers=trader.headers)).json()[0]["id"]
    return trader


class TestAccountMode:
    async def test_the_default_account_is_cash(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Cash cannot borrow, so it cannot be called. The safe default."""
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["mode"] == "CASH"

    async def test_a_margin_account_can_be_requested(self, client: httpx.AsyncClient) -> None:
        trader = await margin_trader(client, "margin@example.com")
        risk = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert risk["mode"] == "MARGIN"

    async def test_a_nonsense_mode_is_refused(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/auth/register",
            json={"email": "x@example.com", "password": PASSWORD, "mode": "LEVERAGE"},
        )
        assert response.status_code == 422


class TestRiskEndpoint:
    async def test_a_flat_cash_account_is_healthy(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["state"] == "HEALTHY"
        assert risk["equity"] == "100000"
        assert risk["maintenance_requirement"] == "0"
        assert risk["deficiency"] == "0"

    async def test_a_cash_account_has_no_leverage(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["cash_buying_power"] == "100000"
        assert risk["overnight_buying_power"] == "100000"

    async def test_a_margin_account_gets_two_to_one(self, client: httpx.AsyncClient) -> None:
        trader = await margin_trader(client, "margin@example.com")
        risk = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert risk["overnight_buying_power"] == "200000"
        assert risk["day_trade_buying_power"] == "400000"

    async def test_the_regime_is_reported(self, client: httpx.AsyncClient, alice: Trader) -> None:
        """The PDT claim is unverified, so which rule is in force is part of the answer."""
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["regime"] == "legacy_pdt"

    async def test_holding_a_position_creates_a_requirement(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "margin@example.com")
        await trader.place(quantity="100")
        await trader.quote(bid="149.98", ask="150.02", bid_size="500", ask_size="500")

        risk = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert risk["maintenance_requirement"] != "0"
        assert risk["margin_ratio_bps"] > 0

    async def test_another_users_risk_is_not_found(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.get(f"/accounts/{alice.account_id}/risk", headers=bob.headers)
        assert response.status_code == 404


class TestBuyingPowerIsEnforced:
    async def test_an_unaffordable_order_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """$100,000 of cash cannot buy $150,000 of stock."""
        await alice.quote(bid="149.98", ask="150.02", bid_size="5000", ask_size="5000")
        response = await alice.place(order_type="LIMIT", limit_price="150", quantity="1000")
        assert response.status_code == 422
        assert "insufficient buying power" in response.json()["detail"]

    async def test_an_affordable_order_goes_through(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote(bid="149.98", ask="150.02", bid_size="5000", ask_size="5000")
        response = await alice.place(order_type="LIMIT", limit_price="150", quantity="100")
        assert response.status_code == 201

    async def test_a_cash_account_cannot_short(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote(bid="149.98", ask="150.02", bid_size="5000", ask_size="5000")
        response = await alice.place(side="SELL", order_type="LIMIT", limit_price="150")
        assert response.status_code == 422
        assert "margin account" in response.json()["detail"]

    async def test_a_margin_account_can_short(self, client: httpx.AsyncClient) -> None:
        trader = await margin_trader(client, "margin@example.com")
        await trader.quote(bid="149.98", ask="150.02", bid_size="5000", ask_size="5000")
        response = await trader.place(side="SELL", order_type="LIMIT", limit_price="150")
        assert response.status_code == 201

    async def test_closing_is_always_allowed(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Refusing a close would trap a trader in the position they are escaping."""
        await alice.place(quantity="100")
        await alice.quote(bid="149.98", ask="150.02", bid_size="500", ask_size="500")
        response = await alice.place(side="SELL", quantity="100")
        assert response.status_code == 201


    async def test_pending_limit_order_reserves_and_cancel_releases_margin(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "pending-margin@example.com")
        await trader.quote(
            symbol="XAUUSD", bid="3001", ask="3002", bid_size="10", ask_size="10"
        )
        before = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        order = await trader.place(
            symbol="XAUUSD",
            order_type="LIMIT",
            limit_price="3000",
            quantity="0.10",
        )
        assert order.status_code == 201, order.text
        reserved = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(reserved["pending_margin"]) > 0
        assert Decimal(reserved["overnight_buying_power"]) < Decimal(
            before["overnight_buying_power"]
        )

        cancelled = await client.delete(
            f"/orders/{order.json()['id']}", headers=trader.headers
        )
        assert cancelled.status_code == 200, cancelled.text
        released = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(released["pending_margin"]) == 0
        assert released["overnight_buying_power"] == before["overnight_buying_power"]


    async def test_partial_fill_moves_reservation_into_open_exposure(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "partial-pending@example.com")
        await trader.quote(
            symbol="XAUUSD", bid="3001", ask="3002", bid_size="1", ask_size="1"
        )
        order = await trader.place(
            symbol="XAUUSD",
            order_type="LIMIT",
            limit_price="3000",
            quantity="0.10",
        )
        assert order.status_code == 201, order.text
        before_fill = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(before_fill["pending_margin"]) > 0

        await trader.quote(
            symbol="XAUUSD", bid="2998", ask="2999", bid_size="0.05", ask_size="0.05"
        )
        after_fill = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(after_fill["pending_margin"]) > 0
        assert Decimal(after_fill["pending_margin"]) < Decimal(before_fill["pending_margin"])

        cancelled = await client.delete(
            f"/orders/{order.json()['id']}", headers=trader.headers
        )
        assert cancelled.status_code == 200, cancelled.text
        after_cancel = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(after_cancel["pending_margin"]) == 0
        assert Decimal(after_cancel["overnight_buying_power"]) > Decimal(
            after_fill["overnight_buying_power"]
        )


class TestMetricsEndpoint:
    async def test_a_new_account_gets_zeroes_not_an_error(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """A client should render the panel from the first second."""
        metrics = (
            await client.get(f"/accounts/{alice.account_id}/metrics", headers=alice.headers)
        ).json()
        assert metrics["periods"] == 0
        assert metrics["is_significant"] is False
        assert metrics["sharpe"] == 0.0

    async def test_money_is_a_string_and_ratios_are_numbers(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        metrics = (
            await client.get(f"/accounts/{alice.account_id}/metrics", headers=alice.headers)
        ).json()
        assert isinstance(metrics["max_drawdown_amount"], str)
        assert isinstance(metrics["sharpe"], float)

    async def test_another_users_metrics_are_not_found(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.get(f"/accounts/{alice.account_id}/metrics", headers=bob.headers)
        assert response.status_code == 404


class TestLeaderboard:
    async def test_it_lists_every_account(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        """Cross-tenant by design: that is what a leaderboard is."""
        board = (await client.get("/leaderboard", headers=alice.headers)).json()
        assert len(board) == 2

    async def test_you_are_marked_and_others_are_pseudonymous(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        """A leaderboard has no reason to also be an account enumerator."""
        board = (await client.get("/leaderboard", headers=alice.headers)).json()
        mine = [row for row in board if row["is_you"]]
        theirs = [row for row in board if not row["is_you"]]

        assert len(mine) == 1
        assert mine[0]["display_name"] == "you"
        assert theirs[0]["display_name"].startswith("trader-")
        assert bob.account_id not in str(board), "no raw account id appears anywhere"

    async def test_ranks_are_dense_and_start_at_one(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        board = (await client.get("/leaderboard", headers=alice.headers)).json()
        assert [row["rank"] for row in board] == [1, 2]

    async def test_the_ordering_is_stable(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        """A board that reshuffles between refreshes reads as broken."""
        first = (await client.get("/leaderboard", headers=alice.headers)).json()
        second = (await client.get("/leaderboard", headers=alice.headers)).json()
        assert [row["display_name"] for row in first] == [row["display_name"] for row in second]

    async def test_it_needs_authentication(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/leaderboard")).status_code == 401

    async def test_the_limit_is_honoured(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        board = (await client.get("/leaderboard?limit=1", headers=alice.headers)).json()
        assert len(board) == 1


class TestTheMarginWatchIsWired:
    async def test_the_app_exposes_a_watch_and_a_gate(self, app: FastAPI) -> None:
        assert app.state.gate is not None
        assert app.state.watch is not None
        assert app.state.equity is not None

    async def test_a_sweep_can_be_driven_by_hand(self, app: FastAPI, alice: Trader) -> None:
        """The tests disable the heartbeat and drive it themselves, because a background
        task deciding to liquidate mid-assertion is the nondeterminism the design
        exists to avoid."""
        emitted = await app.state.watch.sweep()
        assert emitted == [], "a flat, funded account has nothing to report"
        assert app.state.watch.sweeps == 1

    @pytest.mark.parametrize("endpoint", ["risk", "metrics"])
    async def test_the_endpoints_are_in_the_schema(
        self, client: httpx.AsyncClient, endpoint: str
    ) -> None:
        schema = (await client.get("/openapi.json")).json()
        assert f"/accounts/{{account_id}}/{endpoint}" in schema["paths"]
        assert "/leaderboard" in schema["paths"]
