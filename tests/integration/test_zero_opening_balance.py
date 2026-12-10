"""Registration defaults for an unfunded demo account."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from tengine.api.app import create_app
from tengine.api.config import Settings


@pytest.mark.asyncio
async def test_new_account_starts_with_zero_usd_and_no_funding_posting(
    tmp_path: Path,
) -> None:
    settings = Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        database_path=tmp_path / "test.db",
        journal_path=tmp_path / "journal.jsonl",
        market_store_path=tmp_path / "market.duckdb",
        web_root=tmp_path / "no-dashboard",
        seed_deposit="0",
        feed="none",
        margin_watch=False,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            registered = await client.post(
                "/auth/register",
                json={"email": "unfunded@example.com", "password": "correct horse battery"},
            )
            assert registered.status_code == 201
            headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
            accounts = (await client.get("/accounts", headers=headers)).json()
            assert len(accounts) == 1
            account_id = accounts[0]["id"]

            balances = (
                await client.get(f"/accounts/{account_id}/balances", headers=headers)
            ).json()
            assert balances["cash"] == "0"
            assert balances["opening_balance"] == "0"
            assert balances["equity"] == "0"

            ledger = (
                await client.get(f"/accounts/{account_id}/ledger", headers=headers)
            ).json()
            assert ledger == []
