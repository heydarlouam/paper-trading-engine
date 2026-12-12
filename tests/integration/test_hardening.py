"""HTTP hardening seen from outside: 413, 429, headers, and the readiness split.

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
from fastapi import FastAPI
from httpx import ASGITransport

from tengine.api.app import create_app
from tengine.api.config import Settings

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
        assert "connect-src 'self' ws: wss:" in policy, "the live stream is same-origin WS"

    async def test_hsts_is_not_sent_over_plain_http(self, tmp_path: Path) -> None:
        """Pinning a browser to a scheme this host does not serve is unrecoverable."""
        async with _running(_settings(tmp_path, hsts_enabled=True)) as (_, client):
            response = await client.get("/health")

        assert "strict-transport-security" not in response.headers

    async def test_hsts_is_sent_when_https_is_terminated_upstream(self, tmp_path: Path) -> None:
        async with _running(_settings(tmp_path, hsts_enabled=True)) as (_, client):
            response = await client.get("/health", headers={"X-Forwarded-Proto": "https"})

        assert "strict-transport-security" in response.headers
        assert "max-age=" in response.headers["strict-transport-security"]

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
