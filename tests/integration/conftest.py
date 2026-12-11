"""Fixtures for the API integration tests.

Each test gets its own database, its own journal, and its own application instance, so
nothing leaks between them and any test can be run alone. That costs a little startup
time and buys the ability to trust a failure.

The synthetic feed is off. These tests drive every market event by hand, because a
background feed would make fills arrive at times the test did not choose -- which is
exactly the nondeterminism the whole engine design exists to avoid.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport

from tengine.api.app import create_app
from tengine.api.config import Settings

PASSWORD = "correct horse battery staple"

# The seeded universe is fixed: seven contract instruments, and every volume is a
# number of standard lots (0.01 to 1.00 in 0.01 steps). BTCUSD has contract_size 1,
# so 0.10 lots is 0.10 bitcoin and its notional is price * 0.10. Prices below are
# realistic for bitcoin, so the slippage and commission arithmetic are not toy-sized.
SYMBOL = "BTCUSD"
LOT = "0.1"
BID = "59990"
ASK = "60010"
MID = "60000"  # the mid of BID/ASK, which is what a mark and a reference price resolve to


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        admin_registration_key="test-admin-registration-key",
        database_path=tmp_path / "test.db",
        journal_path=tmp_path / "journal.jsonl",
        # Every path the app writes to belongs under tmp_path, this one included.
        # DuckDB takes an exclusive lock on its file, so a default here means the suite
        # writes into the developer's own data directory and fails outright whenever a
        # local server happens to be running.
        market_store_path=tmp_path / "market.duckdb",
        web_root=tmp_path / "no-dashboard",
        seed_deposit="100000",
        feed="none",
        quotes_require_admin=False,
        # Matching API tests explicitly exercise the opt-in peer liquidity mode.
        internal_matching=True,
        # The heartbeat is driven by hand in the tests that need it: a background task
        # deciding to liquidate mid-assertion is the nondeterminism the design avoids.
        margin_watch=False,
    )


@pytest_asyncio.fixture
async def app(settings: Settings) -> AsyncIterator[FastAPI]:
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as session:
        yield session


class Trader:
    """A registered user with an account, and the headers to act as them."""

    def __init__(self, client: httpx.AsyncClient, email: str) -> None:
        self._client = client
        self.email = email
        self.access = ""
        self.refresh = ""
        self.account_id = ""
        self.symbol = SYMBOL

    async def register(self, mode: str | None = None) -> Trader:
        payload: dict[str, object] = {"email": self.email, "password": PASSWORD}
        if mode is not None:
            payload["mode"] = mode
        response = await self._client.post("/auth/register", json=payload)
        response.raise_for_status()
        body = response.json()
        self.access = body["access_token"]
        self.refresh = body["refresh_token"]

        accounts = await self._client.get("/accounts", headers=self.headers)
        self.account_id = accounts.json()[0]["id"]
        return self

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access}"}

    async def place(self, **fields: object) -> httpx.Response:
        payload: dict[str, object] = {
            "account_id": self.account_id,
            "symbol": self.symbol,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": LOT,
        }
        payload.update(fields)
        return await self._client.post("/orders", headers=self.headers, json=payload)

    async def quote(
        self, bid: str = BID, ask: str = ASK, symbol: str | None = None, **sizes: str
    ) -> httpx.Response:
        payload = {"symbol": symbol or self.symbol, "bid": bid, "ask": ask, **sizes}
        return await self._client.post("/market/quote", headers=self.headers, json=payload)


@pytest_asyncio.fixture
async def alice(client: httpx.AsyncClient) -> Trader:
    return await Trader(client, "alice@example.com").register()


@pytest_asyncio.fixture
async def bob(client: httpx.AsyncClient) -> Trader:
    return await Trader(client, "bob@example.com").register()


@pytest_asyncio.fixture
async def maker(client: httpx.AsyncClient) -> Trader:
    """A trader on margin, so they can rest an offer without owning the stock first.

    The matching tests need somebody offering liquidity, and a cash account cannot sell
    what it does not have -- the risk gate refuses it, correctly. Rather than working
    around that, these fixtures use the account type a real short seller would need.
    """
    return await Trader(client, "maker@example.com").register(mode="MARGIN")


@pytest_asyncio.fixture
async def taker(client: httpx.AsyncClient) -> Trader:
    return await Trader(client, "taker@example.com").register(mode="MARGIN")
