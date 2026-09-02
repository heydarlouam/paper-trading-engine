"""The WebSocket stream: the "→ WS push" that completes the Phase 3 chain.

These tests are synchronous and use Starlette's ``TestClient`` rather than the async
``httpx`` client the rest of the integration suite uses. That is not a style choice:
``httpx`` has no WebSocket support without an extra dependency, while ``TestClient``
drives the ASGI socket directly and runs the app's lifespan for us.
"""

from __future__ import annotations

import json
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
        seed_deposit="100000",
        synthetic_feed=False,
        quotes_require_admin=False,
        margin_watch=False,
    )
    return TestClient(create_app(settings))


def register(client: TestClient, email: str) -> tuple[str, str]:
    """Returns (access token, account id)."""
    tokens = client.post("/auth/register", json={"email": email, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    account = client.get("/accounts", headers=headers).json()[0]["id"]
    return tokens["access_token"], account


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
                        "symbol": "AAPL",
                        "side": "BUY",
                        "order_type": "MARKET",
                        "quantity": "100",
                    },
                )
                accepted = json.loads(socket.receive_text())
                assert accepted["event_type"] == "order.accepted"

                client.post(
                    "/market/quote",
                    headers=headers,
                    json={
                        "symbol": "AAPL",
                        "bid": "149.98",
                        "ask": "150.02",
                        "bid_size": "500",
                        "ask_size": "500",
                    },
                )

                # The quote is public and arrives first, then the fill it caused.
                quote = json.loads(socket.receive_text())
                assert quote["event_type"] == "market.quote"
                fill = json.loads(socket.receive_text())
                assert fill["event_type"] == "order.filled"
                assert fill["payload"]["quantity"] == "100"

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
                    json={"symbol": "AAPL", "bid": "149.98", "ask": "150.02"},
                )
                quote = json.loads(socket.receive_text())

        assert quote["payload"]["bid"] == "149.98"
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
                        "symbol": "AAPL",
                        "side": "BUY",
                        "order_type": "MARKET",
                        "quantity": "100",
                    },
                )
                client.post(
                    "/market/quote",
                    headers=alice_headers,
                    json={
                        "symbol": "AAPL",
                        "bid": "149.98",
                        "ask": "150.02",
                        "bid_size": "500",
                        "ask_size": "500",
                    },
                )

                # Bob sees the public quote and nothing else. If the filter were
                # missing, Alice's acceptance would have arrived before it.
                received = json.loads(bob_socket.receive_text())
                assert received["event_type"] == "market.quote"
