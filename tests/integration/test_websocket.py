"""The WebSocket stream: the "→ WS push" that completes the Phase 3 chain.

These tests are synchronous and use Starlette's ``TestClient`` rather than the async
``httpx`` client the rest of the integration suite uses. That is not a style choice:
``httpx`` has no WebSocket support without an extra dependency, while ``TestClient``
drives the ASGI socket directly and runs the app's lifespan for us.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tengine.api.app import create_app
from tengine.api.config import Settings

PASSWORD = "correct horse battery staple"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        database_path=tmp_path / "ws.db",
        journal_path=tmp_path / "ws.jsonl",
        market_store_path=tmp_path / "ws.duckdb",
        web_root=tmp_path / "no-dashboard",
        seed_deposit="100000",
        feed="none",
        quotes_require_admin=False,
        # The tape tests stream a cross between two users, which needs the opt-in
        # peer liquidity mode. Without it no print is ever published and the test
        # waits on a socket that will never speak.
        internal_matching=True,
        margin_watch=False,
    )
    return TestClient(create_app(settings))


def register(client: TestClient, email: str, mode: str | None = None) -> tuple[str, str]:
    """Returns (access token, account id)."""
    payload: dict[str, str] = {"email": email, "password": PASSWORD}
    if mode is not None:
        payload["mode"] = mode
    tokens = client.post("/auth/register", json=payload).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    account = client.get("/accounts", headers=headers).json()[0]["id"]
    return tokens["access_token"], account


def place(
    client: TestClient, token: str, account: str, side: str, price: str, quantity: str
) -> None:
    """Rest a good-till-cancelled limit order, which is what a maker does."""
    response = client.post(
        "/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "account_id": account,
            "symbol": "BTCUSD",
            "side": side,
            "order_type": "LIMIT",
            "limit_price": price,
            "quantity": quantity,
            "time_in_force": "GTC",
        },
    )
    # A silent rejection here would leave the caller waiting on a socket forever, so
    # the helper fails at the request instead of at the timeout.
    assert response.status_code == 201, response.text


class TestAuthentication:
    def test_a_valid_token_is_accepted(self, client: TestClient) -> None:
        with client:
            token, account = register(client, "alice@example.com")
            with client.websocket_connect(f"/ws?token={token}") as socket:
                ready = socket.receive_json()
                assert ready["type"] == "ready"
                assert ready["accounts"] == [account]

    @pytest.mark.parametrize("token", ["", "garbage"], ids=["empty", "garbage"])
    def test_a_bad_token_is_refused(self, client: TestClient, token: str) -> None:
        from starlette.websockets import WebSocketDisconnect

        with (
            client,
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(f"/ws?token={token}") as socket,
        ):
            socket.receive_json()

    def test_a_suspended_user_cannot_open_a_socket(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        from starlette.websockets import WebSocketDisconnect

        with client:
            token, _ = register(client, "suspended@example.com")
            user_id = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()[
                "id"
            ]
            with closing(sqlite3.connect(tmp_path / "ws.db")) as connection:
                connection.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
                connection.commit()
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect(f"/ws?token={token}") as socket,
            ):
                socket.receive_json()

    def test_an_open_socket_is_closed_after_suspension(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from starlette.websockets import WebSocketDisconnect

        from tengine.api import ws as websocket_module

        monkeypatch.setattr(websocket_module, "_AUTH_RECHECK_INTERVAL_SECONDS", 0.05)
        with client:
            token, _ = register(client, "active-then-suspended@example.com")
            user_id = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()[
                "id"
            ]
            with client.websocket_connect(f"/ws?token={token}") as socket:
                assert socket.receive_json()["type"] == "ready"
                with closing(sqlite3.connect(tmp_path / "ws.db")) as connection:
                    connection.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
                    connection.commit()
                with pytest.raises(WebSocketDisconnect):
                    socket.receive_text()

    def test_a_refresh_token_is_not_an_access_token(self, client: TestClient) -> None:
        from starlette.websockets import WebSocketDisconnect

        with client:
            tokens = client.post(
                "/auth/register", json={"email": "alice@example.com", "password": PASSWORD}
            ).json()
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect(f"/ws?token={tokens['refresh_token']}") as socket,
            ):
                socket.receive_json()


class TestStreaming:
    def test_a_fill_is_pushed_to_the_owner(self, client: TestClient) -> None:
        """The end of the acceptance chain: the fill reaches the socket."""
        with client:
            token, account = register(client, "alice@example.com")
            headers = {"Authorization": f"Bearer {token}"}

            with client.websocket_connect(f"/ws?token={token}") as socket:
                assert socket.receive_json()["type"] == "ready"

                client.post(
                    "/orders",
                    headers=headers,
                    json={
                        "account_id": account,
                        "symbol": "BTCUSD",
                        "side": "BUY",
                        "order_type": "MARKET",
                        "quantity": "0.10",
                    },
                )
                accepted = json.loads(socket.receive_text())
                assert accepted["event_type"] == "order.accepted"

                client.post(
                    "/market/quote",
                    headers=headers,
                    json={
                        "symbol": "BTCUSD",
                        "bid": "59990",
                        "ask": "60010",
                        "bid_size": "1.00",
                        "ask_size": "1.00",
                    },
                )

                # The quote is public and arrives first, then the fill it caused.
                quote = json.loads(socket.receive_text())
                assert quote["event_type"] == "market.quote"
                fill = json.loads(socket.receive_text())
                assert fill["event_type"] == "order.filled"
                assert fill["payload"]["quantity"] == "0.1"

    def test_money_arrives_as_a_string_never_a_float(self, client: TestClient) -> None:
        """A JSON number would be a float in every browser, undoing the fixed point."""
        with client:
            token, _ = register(client, "alice@example.com")
            headers = {"Authorization": f"Bearer {token}"}

            with client.websocket_connect(f"/ws?token={token}") as socket:
                socket.receive_json()
                client.post(
                    "/market/quote",
                    headers=headers,
                    json={"symbol": "BTCUSD", "bid": "59990", "ask": "60010"},
                )
                quote = json.loads(socket.receive_text())

        assert quote["payload"]["bid"] == "59990"
        assert isinstance(quote["payload"]["bid"], str)

    def test_another_users_fills_are_not_streamed(self, client: TestClient) -> None:
        """The bus carries every account's events, so this filter is the only thing
        standing between one user's socket and another user's trading."""
        with client:
            alice_token, alice_account = register(client, "alice@example.com")
            bob_token, _ = register(client, "bob@example.com")
            alice_headers = {"Authorization": f"Bearer {alice_token}"}

            with client.websocket_connect(f"/ws?token={bob_token}") as bob_socket:
                assert bob_socket.receive_json()["type"] == "ready"

                client.post(
                    "/orders",
                    headers=alice_headers,
                    json={
                        "account_id": alice_account,
                        "symbol": "BTCUSD",
                        "side": "BUY",
                        "order_type": "MARKET",
                        "quantity": "0.10",
                    },
                )
                client.post(
                    "/market/quote",
                    headers=alice_headers,
                    json={
                        "symbol": "BTCUSD",
                        "bid": "59990",
                        "ask": "60010",
                        "bid_size": "1.00",
                        "ask_size": "1.00",
                    },
                )

                # Bob sees the public quote and nothing else. If the filter were
                # missing, Alice's acceptance would have arrived before it.
                received = json.loads(bob_socket.receive_text())
                assert received["event_type"] == "market.quote"


class TestTheTape:
    """A cross between two users is public; the two fills it causes are not."""

    def test_a_print_reaches_an_uninvolved_socket(self, client: TestClient) -> None:
        """The tape is what makes the matching engine visible to everyone watching,
        and it is safe to broadcast precisely because it names nobody."""
        with client:
            maker_token, maker_account = register(client, "maker@example.com", mode="MARGIN")
            taker_token, taker_account = register(client, "taker@example.com", mode="MARGIN")
            watcher_token, _ = register(client, "watcher@example.com")

            place(client, maker_token, maker_account, "SELL", "60100", "0.50")

            with client.websocket_connect(f"/ws?token={watcher_token}") as socket:
                assert socket.receive_json()["type"] == "ready"

                place(client, taker_token, taker_account, "BUY", "60200", "0.50")

                printed = json.loads(socket.receive_text())
                assert printed["event_type"] == "market.trade_executed"
                assert printed["payload"]["price"] == "60100"
                assert printed["payload"]["quantity"] == "0.5"
                assert printed["payload"]["aggressor"] == "BUY"

    def test_the_print_names_nobody(self, client: TestClient) -> None:
        """If a trade record carried either party, publishing it to every socket would
        leak one account's activity -- which is why the event has no such field."""
        with client:
            maker_token, maker_account = register(client, "maker@example.com", mode="MARGIN")
            taker_token, taker_account = register(client, "taker@example.com", mode="MARGIN")
            watcher_token, _ = register(client, "watcher@example.com")

            place(client, maker_token, maker_account, "SELL", "60100", "0.50")

            with client.websocket_connect(f"/ws?token={watcher_token}") as socket:
                socket.receive_json()
                place(client, taker_token, taker_account, "BUY", "60200", "0.50")
                raw = socket.receive_text()

        assert "account" not in raw
        assert maker_account not in raw
        assert taker_account not in raw

    def test_the_fills_still_go_only_to_their_owners(self, client: TestClient) -> None:
        """The print is the public half. The private half must stay private."""
        with client:
            maker_token, maker_account = register(client, "maker@example.com", mode="MARGIN")
            taker_token, taker_account = register(client, "taker@example.com", mode="MARGIN")

            place(client, maker_token, maker_account, "SELL", "60100", "0.50")

            with client.websocket_connect(f"/ws?token={maker_token}") as socket:
                assert socket.receive_json()["type"] == "ready"
                place(client, taker_token, taker_account, "BUY", "60200", "0.50")

                # The public print, then the maker's own fill -- and nothing belonging
                # to the taker, whose acceptance and fill were published to the bus in
                # between these two.
                assert json.loads(socket.receive_text())["event_type"] == "market.trade_executed"
                fill = json.loads(socket.receive_text())
                assert fill["event_type"] == "order.filled"
                assert fill["payload"]["account_id"] == maker_account
                assert fill["payload"]["side"] == "SELL"
