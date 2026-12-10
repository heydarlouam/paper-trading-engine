"""Projection rebuilds must preserve standard-lot trading economics."""

from __future__ import annotations

from typing import cast

import httpx
import pytest
from fastapi import FastAPI

from tengine.core.events import InstrumentId
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.engine.fees import PerLotFees
from tengine.persistence.bootstrap import load_instrument_multipliers
from tengine.persistence.session import session_scope
from tengine.runtime.recovery import rebuild_projections
from tests.integration.conftest import Trader


@pytest.mark.parametrize(
    ("symbol", "contract_size"),
    [
        ("BTCUSD", 1),
        ("ETHUSD", 1),
        ("UKOIL", 1000),
        ("US30", 1),
        ("USOIL", 1000),
        ("XAGUSD", 100),
        ("XAUUSD", 100),
    ],
)
@pytest.mark.asyncio
async def test_rebuild_preserves_fees_and_contract_size_for_every_instrument(
    symbol: str,
    contract_size: int,
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """Every instrument keeps the per-lot fee and its own contract size on rebuild."""
    trader = await Trader(
        client, f"projection-rebuild-{symbol.lower()}@example.com"
    ).register()

    placed = await trader.place(
        symbol=symbol,
        side="BUY",
        order_type="MARKET",
        quantity="0.01",
    )
    assert placed.status_code == 201

    quote = await client.post(
        "/market/quote",
        headers=trader.headers,
        json={
            "symbol": symbol,
            "bid": "100.00",
            "ask": "100.01",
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
                await client.get(f"/accounts/{trader.account_id}/balances", headers=trader.headers)
            ).json(),
        )
        positions = cast(
            list[dict[str, str]],
            (await client.get("/positions", headers=trader.headers)).json(),
        )
        ledger = cast(
            list[dict[str, str]],
            (
                await client.get(f"/accounts/{trader.account_id}/ledger", headers=trader.headers)
            ).json(),
        )
        return fills, balances, positions, ledger

    before = await read_projection()
    assert len(before[0]) == 1
    assert before[0][0]["quantity"] == "0.01"
    assert Money.parse(before[0][0]["fees"]) == Money.parse("0.40")
    executed_price = Price.parse(before[0][0]["price"])
    assert before[2][0]["quantity"] == "0.01"
    assert before[2][0]["average_cost"] == str(executed_price)

    expected_cost_basis = executed_price.notional(
        Quantity.parse("0.01"), Rounding.HALF_EVEN, contract_size
    )
    assert before[2][0]["cost_basis"] == str(expected_cost_basis)

    async with session_scope(app.state.session_factory) as session:
        contract_sizes = await load_instrument_multipliers(session)

    assert contract_sizes[InstrumentId(symbol)] == contract_size

    written = await rebuild_projections(
        journal=app.state.journal,
        session_factory=app.state.session_factory,
        fee_model=PerLotFees(),
        multipliers=contract_sizes,
    )
    assert written == app.state.journal.last_seq

    after = await read_projection()
    assert after == before
