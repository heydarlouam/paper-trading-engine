"""Projection rebuilds must preserve live trading economics."""

from __future__ import annotations

from typing import cast

import httpx
import pytest
from fastapi import FastAPI

from tengine.core.fixed import Money
from tengine.engine.fees import PerLotFees
from tengine.persistence.bootstrap import load_instrument_multipliers
from tengine.persistence.session import session_scope
from tengine.runtime.recovery import rebuild_projections
from tests.integration.conftest import Trader


@pytest.mark.asyncio
async def test_rebuild_preserves_fees_and_contract_multipliers(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """A rebuilt XAUUSD fill keeps its 40 USD/lot fee and 100-unit contract size."""
    trader = await Trader(client, "projection-rebuild@example.com").register()

    placed = await trader.place(
        symbol="XAUUSD",
        side="BUY",
        order_type="MARKET",
        quantity="0.01",
    )
    assert placed.status_code == 201

    quote = await client.post(
        "/market/quote",
        headers=trader.headers,
        json={
            "symbol": "XAUUSD",
            "bid": "2000.00",
            "ask": "2000.01",
            "bid_size": "0.01",
            "ask_size": "0.01",
        },
    )
    assert quote.status_code == 202

    async def read_projection() -> tuple[
        list[dict[str, str]],
        dict[str, object],
        list[dict[str, str]],
        list[dict[str, str]],
    ]:
        fills = cast(
            list[dict[str, str]],
            (await client.get("/orders/fills", headers=trader.headers)).json(),
        )
        balances = cast(
            dict[str, object],
            (
                await client.get(
                    f"/accounts/{trader.account_id}/balances", headers=trader.headers
                )
            ).json(),
        )
        positions = cast(
            list[dict[str, str]],
            (await client.get("/positions", headers=trader.headers)).json(),
        )
        ledger = cast(
            list[dict[str, str]],
            (
                await client.get(
                    f"/accounts/{trader.account_id}/ledger", headers=trader.headers
                )
            ).json(),
        )
        return fills, balances, positions, ledger

    before = await read_projection()
    assert len(before[0]) == 1
    assert before[0][0]["quantity"] == "0.01"
    assert Money.parse(before[0][0]["fees"]) == Money.parse("0.40")
    # The fill price includes the configured adverse slippage. With XAUUSD quantity
    # 0.01 and multiplier 100, the position cost per standard unit equals the fill price.
    executed_price = before[0][0]["price"]
    assert before[2][0]["average_cost"] == executed_price
    assert before[2][0]["cost_basis"] == executed_price

    async with session_scope(app.state.session_factory) as session:
        multipliers = await load_instrument_multipliers(session)

    written = await rebuild_projections(
        journal=app.state.journal,
        session_factory=app.state.session_factory,
        fee_model=PerLotFees(),
        multipliers=multipliers,
    )
    assert written == app.state.journal.last_seq

    after = await read_projection()
    assert after == before
