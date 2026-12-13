"""The Phase 3 acceptance path, end to end over HTTP.

> order in → fill → ledger → portfolio → WS push

Everything here goes through the real application: real auth, real engine, real
journal, real database. The only thing faked is the market, which is driven by hand so
fills happen exactly when the test says they do.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from tengine.api.app import create_app
from tengine.api.config import Settings
from tests.integration.conftest import ASK, BID, LOT, PASSWORD, SYMBOL, Trader


class TestRegistrationAndAuth:
    async def test_registering_funds_the_account_through_the_ledger(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """The opening balance is a posting, not a number written into a cache."""
        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert balances["cash"] == "100000"
        assert balances["balance"] == "100000"
        assert balances["opening_balance"] == "100000"
        assert balances["equity"] == "100000"

        entries = (
            await client.get(f"/accounts/{alice.account_id}/ledger", headers=alice.headers)
        ).json()
        assert {entry["account_type"] for entry in entries} == {"CASH", "OPENING_BALANCE"}

    async def test_duplicate_email_is_refused(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/auth/register", json={"email": alice.email, "password": PASSWORD}
        )
        assert response.status_code == 409

    async def test_admin_registration_requires_the_server_secret(
        self, client: httpx.AsyncClient
    ) -> None:
        invalid = await client.post(
            "/auth/admin/register",
            json={"email": "root@example.com", "password": PASSWORD, "registration_key": "wrong"},
        )
        assert invalid.status_code == 403

        created = await client.post(
            "/auth/admin/register",
            json={
                "email": "root@example.com",
                "password": PASSWORD,
                "registration_key": "test-admin-registration-key",
            },
        )
        assert created.status_code == 201
        token = created.json()["access_token"]
        me = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        assert me.json()["is_admin"] is True

    async def test_admin_login_rejects_regular_users(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/auth/admin/login", json={"email": alice.email, "password": PASSWORD}
        )
        assert response.status_code == 401

    async def test_admin_login_accepts_registered_administrator(
        self, client: httpx.AsyncClient
    ) -> None:
        await client.post(
            "/auth/admin/register",
            json={
                "email": "root@example.com",
                "password": PASSWORD,
                "registration_key": "test-admin-registration-key",
            },
        )
        response = await client.post(
            "/auth/admin/login", json={"email": "root@example.com", "password": PASSWORD}
        )
        assert response.status_code == 200
        me = await client.get(
            "/auth/me", headers={"Authorization": f"Bearer {response.json()['access_token']}"}
        )
        assert me.json()["is_admin"] is True

    async def test_login_returns_working_tokens(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/auth/login", json={"email": alice.email, "password": PASSWORD}
        )
        assert response.status_code == 200
        token = response.json()["access_token"]
        me = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.json()["email"] == alice.email

    async def test_wrong_password_is_rejected(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post(
            "/auth/login", json={"email": alice.email, "password": "wrong"}
        )
        assert response.status_code == 401

    async def test_unknown_email_looks_identical_to_a_wrong_password(
        self, client: httpx.AsyncClient
    ) -> None:
        """A distinguishable response would turn login into an account enumerator."""
        unknown = await client.post(
            "/auth/login", json={"email": "nobody@example.com", "password": PASSWORD}
        )
        assert unknown.status_code == 401
        assert unknown.json()["detail"] == "incorrect email or password"

    @pytest.mark.parametrize(
        "headers",
        [{}, {"Authorization": "Bearer nonsense"}, {"Authorization": "Basic abc"}],
        ids=["none", "garbage", "wrong-scheme"],
    )
    async def test_protected_routes_need_a_valid_token(
        self, client: httpx.AsyncClient, headers: dict[str, str]
    ) -> None:
        assert (await client.get("/orders", headers=headers)).status_code == 401

    async def test_an_access_token_is_not_a_refresh_token(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Accepting either would quietly turn a 30-minute credential into a fortnight."""
        response = await client.post("/auth/refresh", json={"refresh_token": alice.access})
        assert response.status_code == 401

    async def test_refresh_issues_a_new_pair(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        response = await client.post("/auth/refresh", json={"refresh_token": alice.refresh})
        assert response.status_code == 200
        assert response.json()["access_token"] != alice.access


class TestTheFullPath:
    """Order in → fill → ledger → portfolio. The phase's acceptance criterion."""

    async def test_a_market_order_fills_on_the_next_quote(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        placed = await alice.place()
        assert placed.status_code == 201
        order = placed.json()
        assert order["status"] == "PENDING", "accepted and working, but nothing has traded"

        await alice.quote(bid_size="1.00", ask_size="1.00")

        order = (await client.get(f"/orders/{order['id']}", headers=alice.headers)).json()
        assert order["status"] == "FILLED"
        assert order["filled_quantity"] == LOT

    async def test_the_fill_takes_the_ask_plus_slippage(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """A buy pays more than the ask, never less. See ADR-0007."""
        await alice.place()
        await alice.quote(bid_size="1.00", ask_size="1.00")

        fills = (await client.get("/orders/fills", headers=alice.headers)).json()
        assert len(fills) == 1
        assert float(fills[0]["price"]) > float(ASK)

    async def test_the_ledger_balances_after_the_fill(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.place()
        await alice.quote()

        entries = (
            await client.get(f"/accounts/{alice.account_id}/ledger", headers=alice.headers)
        ).json()
        debits = sum(float(entry["debit"]) for entry in entries)
        credits = sum(float(entry["credit"]) for entry in entries)
        assert debits == credits
        assert {"SECURITIES", "CASH", "OPENING_BALANCE"} <= {
            entry["account_type"] for entry in entries
        }

    async def test_the_position_appears_with_a_mark(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.place()
        await alice.quote()

        positions = (await client.get("/positions", headers=alice.headers)).json()
        assert len(positions) == 1
        held = positions[0]
        assert held["symbol"] == SYMBOL
        assert held["quantity"] == LOT
        assert held["mark"] == BID, f"the long close-out mark is Bid {BID}"
        assert held["unrealized_pnl"] is not None

    async def test_equity_reflects_the_cost_of_trading(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """Buying at Ask and valuing the long at Bid must include the spread."""
        await alice.place()
        await alice.quote()

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert float(balances["equity"]) < 100000
        assert float(balances["unrealized_pnl"]) < 0

    async def test_a_round_trip_realizes_pnl(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.place()
        await alice.quote(bid_size="1.00", ask_size="1.00")
        position = (await client.get("/positions", headers=alice.headers)).json()[0]
        await client.post(
            f"/positions/{position['position_id']}/close",
            headers={**alice.headers, "Idempotency-Key": "round-trip-close-0001"},
            json={"account_id": alice.account_id},
        )
        await alice.quote(bid="60390", ask="60410", bid_size="1.00", ask_size="1.00")

        balances = (
            await client.get(f"/accounts/{alice.account_id}/balances", headers=alice.headers)
        ).json()
        assert float(balances["realized_pnl"]) > 0
        assert (await client.get("/positions", headers=alice.headers)).json() == []

    async def test_closed_trade_result_includes_gross_pnl_fees_and_net_pnl(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.place()
        await alice.quote(bid_size="1.00", ask_size="1.00")
        position = (await client.get("/positions", headers=alice.headers)).json()[0]

        closed = await client.post(
            f"/positions/{position['position_id']}/close",
            headers={**alice.headers, "Idempotency-Key": "trade-result-close-0001"},
            json={"account_id": alice.account_id},
        )
        assert closed.status_code == 201
        await alice.quote(bid="60390", ask="60410", bid_size="1.00", ask_size="1.00")

        response = await client.get(
            f"/accounts/{alice.account_id}/trade-results", headers=alice.headers
        )
        assert response.status_code == 200
        results = response.json()
        assert len(results) == 1
        result = results[0]
        assert result["position_id"] == position["position_id"]
        gross = Decimal(result["realized_pnl"])
        fees = Decimal(result["fees"])
        net = Decimal(result["net_pnl"])
        assert fees > 0
        assert net == gross - fees


class TestOrderLifecycle:
    async def test_a_resting_limit_order_can_be_cancelled(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        order_id = placed.json()["id"]

        cancelled = await client.delete(f"/orders/{order_id}", headers=alice.headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "CANCELED"

    async def test_a_working_order_can_be_amended_without_changing_its_identity(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        original = placed.json()

        amended = await client.patch(
            f"/orders/{original['id']}",
            headers=alice.headers,
            json={
                "quantity": "0.2",
                "limit_price": "58900",
                "stop_price": None,
                "time_in_force": "GTC",
            },
        )

        assert amended.status_code == 200
        current = amended.json()
        assert current["id"] == original["id"]
        assert current["created_at_ns"] == original["created_at_ns"]
        assert current["quantity"] == "0.2"
        assert current["leaves_quantity"] == "0.2"
        assert current["limit_price"] == "58900"
        assert current["time_in_force"] == "GTC"
        assert current["updated_at_ns"] >= original["updated_at_ns"]

    async def test_another_user_cannot_amend_an_order(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        response = await client.patch(
            f"/orders/{placed.json()['id']}",
            headers=bob.headers,
            json={
                "quantity": "0.2",
                "limit_price": "58900",
                "stop_price": None,
                "time_in_force": "GTC",
            },
        )
        assert response.status_code == 404

    async def test_cancelling_twice_is_a_conflict(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        order_id = placed.json()["id"]
        await client.delete(f"/orders/{order_id}", headers=alice.headers)

        again = await client.delete(f"/orders/{order_id}", headers=alice.headers)
        assert again.status_code == 409

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"order_type": "LIMIT"}, "requires a limit price"),
            ({"order_type": "STOP"}, "requires a stop price"),
            ({"limit_price": "59000"}, "must not carry a limit price"),
        ],
        ids=["limit-no-price", "stop-no-price", "market-with-price"],
    )
    async def test_the_engine_rejects_malformed_orders(
        self, alice: Trader, fields: dict[str, str], expected: str
    ) -> None:
        """422, not 400: the request parsed fine, the engine declined it."""
        response = await alice.place(**fields)
        assert response.status_code == 422
        assert expected in response.json()["detail"]

    async def test_a_rejected_order_is_not_recorded(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        """It is malformed by definition; the journal keeps the audit trail."""
        await alice.place(order_type="LIMIT")
        assert (await client.get("/orders", headers=alice.headers)).json() == []

    async def test_an_unknown_symbol_is_a_404(self, alice: Trader) -> None:
        assert (await alice.place(symbol="NOPE")).status_code == 404

    async def test_partial_fills_leave_the_order_working(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        placed = await alice.place(quantity="1.00")
        await alice.quote(ask_size="0.40", bid_size="0.40")

        order = (await client.get(f"/orders/{placed.json()['id']}", headers=alice.headers)).json()
        assert order["status"] == "PARTIALLY_FILLED"
        assert order["filled_quantity"] == "0.4"


class TestTenantIsolation:
    """ADR-0004's compensating controls, exercised through the API."""

    async def test_orders_do_not_leak(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        await alice.place(order_type="LIMIT", limit_price="59000")
        assert len((await client.get("/orders", headers=alice.headers)).json()) == 1
        assert (await client.get("/orders", headers=bob.headers)).json() == []

    async def test_positions_do_not_leak(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        await alice.place()
        await alice.quote()
        assert len((await client.get("/positions", headers=alice.headers)).json()) == 1
        assert (await client.get("/positions", headers=bob.headers)).json() == []

    async def test_another_users_order_is_not_found(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        """404 rather than 403: confirming it exists is itself a leak."""
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        response = await client.get(f"/orders/{placed.json()['id']}", headers=bob.headers)
        assert response.status_code == 404

    async def test_another_users_balances_are_not_found(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.get(f"/accounts/{alice.account_id}/balances", headers=bob.headers)
        assert response.status_code == 404

    async def test_another_users_ledger_is_not_found(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        response = await client.get(f"/accounts/{alice.account_id}/ledger", headers=bob.headers)
        assert response.status_code == 404

    async def test_trading_on_another_users_account_is_refused(
        self, alice: Trader, bob: Trader
    ) -> None:
        bob.account_id = alice.account_id
        assert (await bob.place()).status_code == 404

    async def test_cancelling_another_users_order_is_refused(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        placed = await alice.place(order_type="LIMIT", limit_price="59000")
        response = await client.delete(f"/orders/{placed.json()['id']}", headers=bob.headers)
        assert response.status_code == 404

    async def test_accounts_list_only_your_own(
        self, client: httpx.AsyncClient, alice: Trader, bob: Trader
    ) -> None:
        listed = (await client.get("/accounts", headers=bob.headers)).json()
        assert [account["id"] for account in listed] == [bob.account_id]


class TestMarketData:
    async def test_a_crossed_quote_is_refused(self, alice: Trader) -> None:
        """Bid above ask is not a market; accepting it would fill both sides at once."""
        response = await alice.quote(bid="60020", ask="60000")
        assert response.status_code == 422
        assert "crossed" in response.json()["detail"]

    async def test_the_last_quote_is_readable(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.quote()
        quote = (await client.get(f"/market/quote/{SYMBOL}", headers=alice.headers)).json()
        assert quote["bid"] == BID
        assert quote["ask"] == ASK

    async def test_book_exposes_independent_index_and_mark_prices(
        self, app: FastAPI, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        from tengine.core.events import IndexPriceUpdated, InstrumentId, MarkPriceUpdated
        from tengine.core.fixed import Price

        instrument = InstrumentId(SYMBOL)
        await app.state.runner.submit(
            IndexPriceUpdated(
                ts_ns=1_700_000_000_000_000_000,
                instrument_id=instrument,
                price=Price.parse("60005"),
                source_count=2,
            )
        )
        await app.state.runner.submit(
            MarkPriceUpdated(
                ts_ns=1_700_000_000_000_000_001,
                instrument_id=instrument,
                price=Price.parse("60006"),
                index_price=Price.parse("60005"),
                premium_bps=1,
            )
        )

        response = await client.get(f"/market/book/{SYMBOL}", headers=alice.headers)
        assert response.status_code == 200
        body = response.json()
        assert body["index_price"] == "60005"
        assert body["mark_price"] == "60006"
        assert body["mark_index_price"] == "60005"
        assert body["mark_premium_bps"] == 1

    async def test_instruments_are_listed(self, client: httpx.AsyncClient) -> None:
        """Exactly the seven contract symbols the demo seeds, and no others."""
        rows = (await client.get("/instruments")).json()
        assert {row["symbol"] for row in rows} == {
            "BTCUSD",
            "ETHUSD",
            "UKOIL",
            "US30",
            "USOIL",
            "XAGUSD",
            "XAUUSD",
        }
        by_symbol = {row["symbol"]: row for row in rows}
        assert by_symbol["XAUUSD"]["contract_size"] == "100"
        assert by_symbol["BTCUSD"]["contract_size"] == "1"
        assert by_symbol["USOIL"]["step_size"] == "0.01"
        assert by_symbol["USOIL"]["max_size"] == "1.00"


class TestOperations:
    async def test_health_reports_engine_progress(
        self, client: httpx.AsyncClient, alice: Trader
    ) -> None:
        await alice.place(order_type="LIMIT", limit_price="59000")
        health = (await client.get("/health")).json()
        assert health["status"] == "ok"
        assert health["events_processed"] > 0
        assert health["journal_seq"] > 0
        assert health["working_orders"] == 1

    async def test_the_journal_records_every_event(self, app: FastAPI, alice: Trader) -> None:
        """The journal is the audit trail; the tables are projections of it."""
        before = app.state.journal.last_seq
        await alice.place()
        await alice.quote()
        assert app.state.journal.last_seq > before

    async def test_openapi_is_served(self, client: httpx.AsyncClient) -> None:
        """Swagger is the demo surface until the React app exists."""
        schema = (await client.get("/openapi.json")).json()
        assert "/orders" in schema["paths"]
        assert "/auth/login" in schema["paths"]


class TestTheDashboardMount:
    """The bundle is served by this app, from the same origin as the API.

    The ordering is the part worth a test. A ``StaticFiles`` mount at "/" is a
    catch-all, and one registered before the routers would answer ``GET /orders`` with
    index.html -- a 200 carrying HTML where JSON was expected, which fails far away from
    its cause.
    """

    async def test_the_api_still_wins_every_path_it_owns(
        self, tmp_path: Path, alice: Trader, client: httpx.AsyncClient
    ) -> None:
        assert (await client.get("/orders", headers=alice.headers)).status_code == 200
        assert (await client.get("/health")).status_code == 200
        assert (await client.get(f"/market/book/{SYMBOL}")).status_code == 200

    async def test_an_absent_bundle_leaves_the_api_working(self, client: httpx.AsyncClient) -> None:
        """Development and CI both run with no build output, so this is the normal case
        rather than a degraded one."""
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/nothing-here")).status_code == 404

    async def test_api_root_does_not_serve_a_web_bundle(self, tmp_path: Path) -> None:
        """The frontend is served by Vite or a dedicated web host, never by the API."""
        web = tmp_path / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><title>tengine</title>", encoding="utf-8")

        settings = Settings(
            secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
            database_path=tmp_path / "web.db",
            journal_path=tmp_path / "web.jsonl",
            market_store_path=tmp_path / "web.duckdb",
            feed="none",
            margin_watch=False,
            web_root=web,
        )
        application = create_app(settings)
        async with application.router.lifespan_context(application):
            transport = ASGITransport(app=application)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as web_client:
                assert (await web_client.get("/")).status_code == 404
