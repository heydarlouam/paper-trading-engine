"""The margin ratio is ``null`` when it is undefined, and a number when it is defined.

A flat account has no exposure, so equity over used margin is not a number. Reporting 0 would
read as "zero equity covers the book", which is a different and alarming statement.
"""

from __future__ import annotations

import httpx

from tests.integration.conftest import Trader


async def _risk(client: httpx.AsyncClient, trader: Trader) -> dict[str, object]:
    response = await client.get(f"/accounts/{trader.account_id}/risk", headers=trader.headers)
    assert response.status_code == 200
    return response.json()


async def test_a_flat_account_reports_no_margin_ratio(
    client: httpx.AsyncClient, alice: Trader
) -> None:
    assert (await _risk(client, alice))["margin_level_bps"] is None


async def test_an_account_with_exposure_reports_a_number(
    client: httpx.AsyncClient, alice: Trader
) -> None:
    await alice.place()
    await alice.quote(bid_size="1.00", ask_size="1.00")
    ratio = (await _risk(client, alice))["margin_level_bps"]
    assert isinstance(ratio, int)
    assert ratio > 0
