"""The risk, metrics, and leaderboard endpoints."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from tests.integration.conftest import LOT, PASSWORD, Trader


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
    async def test_the_demo_account_is_a_margin_account(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """This deployment runs one 1:300 leverage policy for every account.

        The bootstrap moves every account to MARGIN, so a registered account is a
        margin account whether or not the caller asked for one.
        """
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["mode"] == "MARGIN"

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

    async def test_the_1_to_300_policy_sets_the_three_buying_powers(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Cash is unchanged; overnight buys 300x the uncommitted equity.

        A flat account has committed nothing, so its 100,000 of equity supports
        30,000,000 of notional overnight. Intraday is four times maintenance excess,
        which is 400,000 while the account holds nothing.
        """
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["cash_buying_power"] == "100000"
        assert risk["overnight_buying_power"] == "30000000"
        assert risk["day_trade_buying_power"] == "400000"

    async def test_the_regime_is_reported(self, client: httpx.AsyncClient, alice: Trader) -> None:
        """Which day-trading rule is in force is part of the answer, so it is reported."""
        risk = (
            await client.get(f"/accounts/{alice.account_id}/risk", headers=alice.headers)
        ).json()
        assert risk["regime"] == "intraday_margin"

    async def test_holding_a_position_creates_a_requirement(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "margin@example.com")
        await trader.place()
        await trader.quote(bid_size="1.00", ask_size="1.00")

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
    async def test_the_volume_cap_binds_before_buying_power_does(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Under 1:300 the largest allowed order is still affordable, so the cap binds.

        XAUUSD's contract size is 100: a full lot at 3,000 is 300,000 of notional,
        which 30,000,000 of overnight buying power covers. What the API refuses is a
        volume above the instrument's 1.00-lot maximum, and it refuses it as a 422.
        """
        await alice.quote(symbol="XAUUSD", bid="2999", ask="3001")
        oversized = await alice.place(
            symbol="XAUUSD", order_type="LIMIT", limit_price="3000", quantity="2.00"
        )
        assert oversized.status_code == 422
        assert "between" in oversized.json()["detail"]

        full_lot = await alice.place(
            symbol="XAUUSD", order_type="LIMIT", limit_price="3000", quantity="1.00"
        )
        assert full_lot.status_code == 201, full_lot.text

    async def test_an_affordable_order_goes_through(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        response = await alice.place(order_type="LIMIT", limit_price="60000")
        assert response.status_code == 201

    async def test_a_flat_margin_account_can_short(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Every account on this deployment is a margin account, so a short is allowed.

        The cash-account refusal in ``risk.pretrade`` is covered by the unit tests; it
        is unreachable over this API because the deployment forces MARGIN.
        """
        await alice.quote()
        response = await alice.place(side="SELL", order_type="LIMIT", limit_price="60000")
        assert response.status_code == 201, response.text

    async def test_closing_is_always_allowed(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Refusing a close would trap a trader in the position they are escaping."""
        await alice.place()
        await alice.quote(bid_size="1.00", ask_size="1.00")
        position = (await client.get("/positions", headers=alice.headers)).json()[0]
        response = await client.post(
            f"/positions/{position['position_id']}/close",
            headers={**alice.headers, "Idempotency-Key": "risk-close-0001"},
            json={"account_id": alice.account_id, "quantity": LOT},
        )
        assert response.status_code == 201, response.text

    async def test_pending_limit_order_reserves_and_cancel_releases_margin(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "pending-margin@example.com")
        await trader.quote(symbol="XAUUSD", bid="3001", ask="3002", bid_size="10", ask_size="10")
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

        cancelled = await client.delete(f"/orders/{order.json()['id']}", headers=trader.headers)
        assert cancelled.status_code == 200, cancelled.text
        released = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(released["pending_margin"]) == 0
        assert released["overnight_buying_power"] == before["overnight_buying_power"]

    async def test_multiple_pending_orders_cannot_overcommit_the_same_margin(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "pending-overcommit@example.com")
        await trader.quote(
            symbol="XAUUSD",
            bid="299999",
            ask="300001",
            bid_size="10",
            ask_size="10",
        )

        first = await trader.place(
            symbol="XAUUSD",
            order_type="LIMIT",
            limit_price="300000",
            quantity="0.60",
        )
        assert first.status_code == 201, first.text
        reserved = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        first_reserve = Decimal(reserved["pending_margin"])
        assert first_reserve > Decimal("60000")

        # Each order would fit against the original 100,000 equity in isolation.
        # Together they need more than the account's 1:300 initial-margin capacity.
        second = await trader.place(
            symbol="XAUUSD",
            order_type="LIMIT",
            limit_price="300000",
            quantity="0.60",
        )
        assert second.status_code == 422, second.text

        after_rejection = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(after_rejection["pending_margin"]) == first_reserve
        orders = (await client.get("/orders", headers=trader.headers)).json()
        assert len(orders) == 1

    async def test_amendment_releases_old_reserve_and_rejects_an_unaffordable_increase(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "amend-margin@example.com")
        await trader.quote(
            symbol="XAUUSD",
            bid="299999",
            ask="300001",
            bid_size="10",
            ask_size="10",
        )
        placed = await trader.place(
            symbol="XAUUSD",
            order_type="LIMIT",
            limit_price="300000",
            quantity="0.60",
        )
        assert placed.status_code == 201, placed.text
        order_id = placed.json()["id"]

        before = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        original_reserve = Decimal(before["pending_margin"])
        assert original_reserve > 0

        rejected = await client.patch(
            f"/orders/{order_id}",
            headers=trader.headers,
            json={
                "quantity": "1.00",
                "limit_price": "300000",
                "stop_price": None,
                "time_in_force": "GTC",
            },
        )
        assert rejected.status_code == 409, rejected.text

        after_rejection = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(after_rejection["pending_margin"]) == original_reserve
        current = (await client.get(f"/orders/{order_id}", headers=trader.headers)).json()
        assert current["quantity"] == "0.60"

        accepted = await client.patch(
            f"/orders/{order_id}",
            headers=trader.headers,
            json={
                "quantity": "0.40",
                "limit_price": "300000",
                "stop_price": None,
                "time_in_force": "GTC",
            },
        )
        assert accepted.status_code == 200, accepted.text
        after_amendment = (
            await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
        ).json()
        assert Decimal(after_amendment["pending_margin"]) < original_reserve
        assert accepted.json()["quantity"] == "0.40"

    async def test_partial_fill_moves_reservation_into_open_exposure(
        self, client: httpx.AsyncClient
    ) -> None:
        trader = await margin_trader(client, "partial-pending@example.com")
        await trader.quote(symbol="XAUUSD", bid="3001", ask="3002", bid_size="1", ask_size="1")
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

        cancelled = await client.delete(f"/orders/{order.json()['id']}", headers=trader.headers)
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
