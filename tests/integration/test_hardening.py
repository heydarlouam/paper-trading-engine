"""HTTP hardening seen from outside: 413, 429, headers, readiness, and route coverage.

Each test builds its own application with its own settings, because the interesting
cases are the *configured* ones -- a body ceiling of a few hundred bytes and an auth
budget of one request per minute are not settings a shared deployment would use, and
writing the tests against the defaults would mean sending a megabyte to prove a
kilobyte rule.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.api.middleware import request_group

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "secret_key": SECRET,
        "database_path": tmp_path / "hardening.db",
        "journal_path": tmp_path / "hardening.jsonl",
        "market_store_path": tmp_path / "hardening.duckdb",
        "web_root": tmp_path / "no-dashboard",
        "seed_deposit": "1000",
        "feed": "none",
        "margin_watch": False,
    }
    values.update(overrides)
    return Settings(**values)


@asynccontextmanager
async def _running(settings: Settings) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    application = create_app(settings)
    async with (
        application.router.lifespan_context(application),
        httpx.AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testserver"
        ) as client,
    ):
        yield application, client


class TestReadiness:
    async def test_ready_when_every_required_dependency_answers(self, tmp_path: Path) -> None:
        async with _running(_settings(tmp_path)) as (_, client):
            response = await client.get("/readyz")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["checks"]["database"]["ok"] is True
        assert body["checks"]["journal"]["ok"] is True
        assert body["checks"]["writer"]["ok"] is True
        # Reported, never required: feed=none is a supported deployment.
        assert body["checks"]["market_data"]["required"] is False

    async def test_not_ready_when_the_writer_is_down(self, tmp_path: Path) -> None:
        """A live process with a dead writer cannot take an order, so it is not ready.

        This is the distinction the endpoint exists for: ``/health`` still answers 200
        here, which is exactly why readiness has to be a separate question.
        """
        async with _running(_settings(tmp_path)) as (application, client):
            await application.state.runner.stop()
            readiness = await client.get("/readyz")
            liveness = await client.get("/health")

        assert readiness.status_code == 503
        assert readiness.json()["status"] == "not_ready"
        assert readiness.json()["checks"]["writer"]["ok"] is False
        assert liveness.status_code == 200

    async def test_not_ready_when_the_journal_handle_is_closed(self, tmp_path: Path) -> None:
        """A closed descriptor still looks fine to a permission check, and cannot write."""
        async with _running(_settings(tmp_path)) as (application, client):
            application.state.journal.close()
            response = await client.get("/readyz")

        assert response.status_code == 503
        assert response.json()["checks"]["journal"]["ok"] is False
        assert "closed" in response.json()["checks"]["journal"]["error"]

    async def test_health_keeps_its_existing_shape(self, tmp_path: Path) -> None:
        """Backward compatibility: existing consumers read ``status`` and the counters."""
        async with _running(_settings(tmp_path)) as (_, client):
            body = (await client.get("/health")).json()

        assert body["status"] == "ok"
        assert {"database", "events_processed", "journal_seq", "working_orders"} <= set(body)


class TestRateLimits:
    async def test_exceeding_the_auth_budget_answers_429_with_retry_after(
        self, tmp_path: Path
    ) -> None:
        async with _running(_settings(tmp_path, rate_limit_auth_per_minute=1)) as (_, client):
            first = await client.post(
                "/auth/login", json={"email": "nobody@example.com", "password": "wrong-password"}
            )
            second = await client.post(
                "/auth/login", json={"email": "nobody@example.com", "password": "wrong-password"}
            )
            probes = await client.get("/health")

        assert first.status_code == 401
        assert second.status_code == 429
        assert int(second.headers["retry-after"]) >= 1
        assert second.json()["limit_group"] == "auth"
        assert probes.status_code == 200, "a probe must never be throttled"

    async def test_the_trade_budget_is_per_account(self, tmp_path: Path) -> None:
        """One trader spending the trade budget must not block another trader."""
        async with _running(
            _settings(tmp_path, rate_limit_trade_per_minute=1, rate_limit_auth_per_minute=100)
        ) as (_, client):
            tokens = []
            for email in ("first@example.com", "second@example.com"):
                created = await client.post(
                    "/auth/register", json={"email": email, "password": "correct horse battery"}
                )
                tokens.append(created.json()["access_token"])

            async def place(token: str) -> httpx.Response:
                accounts = await client.get(
                    "/accounts", headers={"Authorization": f"Bearer {token}"}
                )
                return await client.post(
                    "/orders",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "account_id": accounts.json()[0]["id"],
                        "symbol": "BTCUSD",
                        "side": "BUY",
                        "order_type": "LIMIT",
                        "quantity": "0.01",
                        "limit_price": "50000",
                    },
                )

            first_allowed = await place(tokens[0])
            first_refused = await place(tokens[0])
            second_allowed = await place(tokens[1])

        assert first_allowed.status_code == 201
        assert first_refused.status_code == 429
        assert second_allowed.status_code == 201

    async def test_a_financial_request_draws_on_the_trade_budget(self, tmp_path: Path) -> None:
        """A deposit request is a mutation, not a read, and must not be cheap.

        The classification is asserted over the real route rather than a copy of it: the
        request is refused by the budget before any handler runs.
        """
        async with _running(
            _settings(tmp_path, rate_limit_trade_per_minute=1, rate_limit_auth_per_minute=100)
        ) as (_, client):
            created = await client.post(
                "/auth/register",
                json={"email": "funds@example.com", "password": "correct horse battery"},
            )
            token = created.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            account = (await client.get("/accounts", headers=headers)).json()[0]["id"]

            first = await client.post(
                f"/accounts/{account}/deposits",
                headers={**headers, "Idempotency-Key": "deposit-budget-probe-1"},
                json={"amount": "10", "reason": "budget probe"},
            )
            second = await client.post(
                f"/accounts/{account}/withdrawals",
                headers={**headers, "Idempotency-Key": "withdraw-budget-probe-1"},
                json={"amount": "10", "reason": "budget probe"},
            )

        assert first.status_code in {201, 409, 422}, "the first request must be judged on merit"
        assert second.status_code == 429
        assert second.json()["limit_group"] == "trade"

    async def test_limiting_can_be_switched_off_explicitly(self, tmp_path: Path) -> None:
        async with _running(
            _settings(tmp_path, rate_limit_enabled=False, rate_limit_auth_per_minute=1)
        ) as (_, client):
            for _ in range(3):
                response = await client.post(
                    "/auth/login", json={"email": "nobody@example.com", "password": "wrong"}
                )

        assert response.status_code == 401, "rate limiting is a decision, not a law of physics"


class TestBodySizeLimit:
    async def test_an_oversized_body_is_refused_with_413(self, tmp_path: Path) -> None:
        async with _running(_settings(tmp_path, max_request_bytes=512)) as (_, client):
            response = await client.post(
                "/auth/login",
                json={"email": "someone@example.com", "password": "x" * 4096},
            )

        assert response.status_code == 413
        assert "512" in response.json()["detail"]

    async def test_an_ordinary_request_is_unaffected(self, tmp_path: Path) -> None:
        async with _running(_settings(tmp_path, max_request_bytes=4096)) as (_, client):
            response = await client.post(
                "/auth/register",
                json={"email": "normal@example.com", "password": "correct horse battery"},
            )

        assert response.status_code == 201


class TestSecurityHeaders:
    async def test_the_defensive_headers_are_present(self, tmp_path: Path) -> None:
        async with _running(_settings(tmp_path)) as (_, client):
            response = await client.get("/health")

        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "same-origin"

        policy = response.headers["content-security-policy"]
        assert "default-src 'self'" in policy
        assert "script-src 'self'" in policy, "the built bundle has no inline script"
        assert "frame-ancestors 'none'" in policy
        # The socket is named by origin, not by scheme: one destination, not any host.
        assert "connect-src 'self' ws://testserver" in policy
        assert "ws: " not in policy and not policy.endswith("wss:")

    async def test_hsts_is_not_sent_over_plain_http(self, tmp_path: Path) -> None:
        """Pinning a browser to a scheme this host does not serve is unrecoverable."""
        async with _running(_settings(tmp_path, hsts_enabled=True)) as (_, client):
            response = await client.get("/health")

        assert "strict-transport-security" not in response.headers

    async def test_a_forwarded_header_without_a_trusted_proxy_is_ignored(
        self, tmp_path: Path
    ) -> None:
        """X-Forwarded-Proto is client-supplied. Believing it by default is a bug."""
        async with _running(_settings(tmp_path, hsts_enabled=True)) as (_, client):
            response = await client.get("/health", headers={"X-Forwarded-Proto": "https"})

        assert "strict-transport-security" not in response.headers

    async def test_hsts_is_sent_when_a_trusted_proxy_terminates_tls(self, tmp_path: Path) -> None:
        async with _running(
            _settings(tmp_path, hsts_enabled=True, trusted_proxies=("127.0.0.1",))
        ) as (_, client):
            response = await client.get("/health", headers={"X-Forwarded-Proto": "https"})

        assert "strict-transport-security" in response.headers
        assert "includeSubDomains" not in response.headers["strict-transport-security"]

    async def test_the_429_and_413_responses_carry_the_headers_too(self, tmp_path: Path) -> None:
        """A hardened response is still a response: the browser renders the error page."""
        async with _running(
            _settings(
                tmp_path,
                max_request_bytes=512,
                rate_limit_auth_per_minute=1,
            )
        ) as (_, client):
            too_large = await client.post(
                "/auth/login", json={"email": "a@example.com", "password": "x" * 4096}
            )
            await client.post("/auth/login", json={"email": "a@example.com", "password": "x"})
            limited = await client.post(
                "/auth/login", json={"email": "a@example.com", "password": "x"}
            )

        assert too_large.status_code == 413
        assert limited.status_code == 429
        for response in (too_large, limited):
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-security-policy"]


class TestRouteCoverage:
    """Classification is checked against the routes the application actually registers.

    The OpenAPI document is the source of truth here rather than ``app.routes``: the
    router internals are framework detail (this FastAPI keeps included routers wrapped),
    while the document is exactly the set of paths and methods the API serves.
    """

    async def test_no_mutating_route_falls_into_the_general_budget(self, app: FastAPI) -> None:
        offenders = sorted(
            f"{method.upper()} {path}"
            for path, operations in app.openapi()["paths"].items()
            for method in operations
            if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
            and path not in {"/health", "/readyz"}
            and request_group(method.upper(), path) == "general"
        )

        assert offenders == [], f"these mutations would share the read budget: {offenders}"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("post", "/orders"),
            ("put", "/orders/positions/{position_id}/protection"),
            ("patch", "/orders/{order_id}"),
            ("delete", "/orders/{order_id}"),
            ("post", "/positions/{position_id}/close"),
            ("post", "/market/quote"),
            ("post", "/accounts/{account_id}/deposits"),
            ("post", "/accounts/{account_id}/withdrawals"),
            ("post", "/admin/deposits/{request_id}/approve"),
            ("post", "/admin/withdrawals/{request_id}/approve"),
            ("patch", "/admin/users/{user_id}/status"),
        ],
    )
    async def test_sensitive_mutations_are_accounted_for(
        self, method: str, path: str, app: FastAPI
    ) -> None:
        operations = app.openapi()["paths"].get(path)

        assert operations is not None, "the route moved; update the classification test"
        assert method in operations, "the method moved; update the classification test"
        assert request_group(method.upper(), path) != "general"
