"""The options prototype is not part of the accepted CFD customer API.

Pricing and contract mathematics remain covered by unit tests, but options chains,
quotes and implied-volatility endpoints must not be exposed by the active application.
"""

from __future__ import annotations

import httpx


async def test_options_routes_are_not_in_the_customer_openapi_schema(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert not any(path.startswith("/options/") for path in response.json()["paths"])


async def test_options_endpoints_are_not_mounted(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/options/chain/BTCUSD")
    assert response.status_code == 404
