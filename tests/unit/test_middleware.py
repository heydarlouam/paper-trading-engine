"""Contracts of the HTTP hardening middleware, driven without an HTTP client.

Four behaviours are tested here rather than through the API:

* the **streamed** body limit, because a client that omits ``Content-Length`` is exactly
  the case the header check cannot see, and an ASGI test client always sets it;
* the limiter's window arithmetic and its **hard capacity bound**, because both are easy
  to get subtly wrong and a clock stub makes the boundary explicit;
* HTTPS detection behind a proxy, where the header is client-supplied and only a trusted
  peer may be believed;
* the WebSocket origin in the policy, which must name this application and nothing else.

Everything else -- status codes, readiness, header presence -- is exercised over the real
application in ``tests/integration/test_hardening.py``.
"""

from __future__ import annotations

import pytest

from tengine.api.config import Settings
from tengine.api.middleware import (
    BodySizeLimitMiddleware,
    RateLimiter,
    SecurityHeadersMiddleware,
    client_identity,
    request_group,
)
from tengine.api.security import issue_tokens

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"


class Recorder:
    """Collects what the middleware sent back."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def __call__(self, message: dict[str, object]) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int | None:
        for message in self.messages:
            if message["type"] == "http.response.start":
                return int(message["status"])  # type: ignore[arg-type]
        return None

    @property
    def headers(self) -> dict[str, str]:
        for message in self.messages:
            if message["type"] == "http.response.start":
                return {
                    key.decode().lower(): value.decode()  # type: ignore[union-attr]
                    for key, value in message["headers"]  # type: ignore[union-attr]
                }
        return {}


class Responder:
    """An application that answers 200 with no headers of its own."""

    async def __call__(self, scope: object, receive: object, send: object) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[operator]
        await send({"type": "http.response.body", "body": b""})  # type: ignore[operator]


class BodyReader:
    """A minimal ASGI application that reads the whole body."""

    def __init__(self) -> None:
        self.received = 0
        self.called = False

    async def __call__(self, scope: object, receive: object, send: object) -> None:
        self.called = True
        while True:
            message = await receive()  # type: ignore[operator]
            if message["type"] == "http.disconnect":
                break
            self.received += len(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[operator]
        await send({"type": "http.response.body", "body": b"ok"})  # type: ignore[operator]


def _scope(
    headers: list[tuple[bytes, bytes]] | None = None,
    *,
    scheme: str = "http",
    client: tuple[str, int] = ("203.0.113.9", 51000),
) -> dict[str, object]:
    return {
        "type": "http",
        "method": "POST",
        "path": "/orders",
        "scheme": scheme,
        "headers": headers or [],
        "client": client,
    }


async def _unused(*args: object) -> dict[str, object]:
    """A receive callable for cases where the body is never read."""
    return {"type": "http.disconnect"}


async def _headers_for(settings: Settings, scope: dict[str, object]) -> dict[str, str]:
    middleware = SecurityHeadersMiddleware(Responder(), settings=settings)
    recorder = Recorder()
    await middleware(scope, _unused, recorder)  # type: ignore[arg-type]
    return recorder.headers


class TestBodySizeLimit:
    async def test_a_declared_length_over_the_ceiling_is_refused_before_reading(self) -> None:
        reader = BodyReader()
        recorder = Recorder()
        middleware = BodySizeLimitMiddleware(reader, max_bytes=1024)

        await middleware(  # type: ignore[arg-type]
            _scope([(b"content-length", b"1048576")]), _unused, recorder
        )

        assert recorder.status == 413
        assert reader.called is False, "the body must never be read once the header is decisive"
        assert reader.received == 0

    async def test_a_streamed_body_cannot_bypass_the_limit(self) -> None:
        """No Content-Length, one chunk past the ceiling: still 413."""
        reader = BodyReader()
        recorder = Recorder()
        middleware = BodySizeLimitMiddleware(reader, max_bytes=1000)

        chunks = [b"a" * 600, b"b" * 600]

        async def receive() -> dict[str, object]:
            if chunks:
                body = chunks.pop(0)
                return {"type": "http.request", "body": body, "more_body": bool(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        await middleware(_scope(), receive, recorder)  # type: ignore[arg-type]

        assert recorder.status == 413
        assert reader.received <= 1000, "the reader must not see more than the ceiling"

    async def test_a_body_within_the_limit_reaches_the_application(self) -> None:
        reader = BodyReader()
        recorder = Recorder()
        middleware = BodySizeLimitMiddleware(reader, max_bytes=1000)

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"tiny", "more_body": False}

        await middleware(_scope(), receive, recorder)  # type: ignore[arg-type]

        assert recorder.status == 200
        assert reader.received == 4

    async def test_a_websocket_scope_is_passed_through_untouched(self) -> None:
        reader = BodyReader()
        recorder = Recorder()
        middleware = BodySizeLimitMiddleware(reader, max_bytes=1)
        scope = {"type": "websocket", "path": "/ws"}

        await middleware(scope, _unused, recorder)  # type: ignore[arg-type]

        assert reader.called is True
        assert recorder.status == 200


class TestRateLimiter:
    def test_the_budget_is_spent_and_then_refused_with_a_wait(self) -> None:
        now = [0.0]
        limiter = RateLimiter({"trade": 2}, clock=lambda: now[0])

        assert limiter.take("trade", "account:a") is None
        assert limiter.take("trade", "account:a") is None
        retry = limiter.take("trade", "account:a")
        assert retry is not None and retry >= 1

    def test_a_client_is_not_punished_for_another_clients_usage(self) -> None:
        limiter = RateLimiter({"trade": 1}, clock=lambda: 0.0)

        assert limiter.take("trade", "account:a") is None
        assert limiter.take("trade", "account:b") is None, "a shared budget would be a bug"

    def test_the_window_rolls_over_and_restores_the_budget(self) -> None:
        now = [0.0]
        limiter = RateLimiter({"trade": 1}, clock=lambda: now[0])

        assert limiter.take("trade", "account:a") is None
        assert limiter.take("trade", "account:a") is not None

        now[0] = 61.0
        assert limiter.take("trade", "account:a") is None, "the next minute is a fresh budget"

    def test_a_zero_limit_disables_the_group(self) -> None:
        limiter = RateLimiter({"trade": 0}, clock=lambda: 0.0)
        for _ in range(50):
            assert limiter.take("trade", "account:a") is None


class TestRateLimiterCapacity:
    """The bucket table is hard-bounded, including when nothing has expired."""

    def test_the_table_never_exceeds_its_capacity(self) -> None:
        limiter = RateLimiter({"trade": 10}, clock=lambda: 0.0, max_keys=3)

        for index in range(3):
            assert limiter.take("trade", f"ip:10.0.0.{index}") is None
        assert limiter.size == 3

        for index in range(100):
            refused = limiter.take("trade", f"ip:198.51.100.{index}")
            assert refused is not None, "a full table must refuse new identities"
            assert refused >= 1

        assert limiter.size == 3, "capacity is a bound, not a suggestion"

    def test_a_new_identity_is_refused_rather_than_evicting_a_live_bucket(self) -> None:
        """Evicting a live bucket would let an attacker erase their own usage."""
        limiter = RateLimiter({"trade": 1}, clock=lambda: 0.0, max_keys=1)

        assert limiter.take("trade", "ip:10.0.0.1") is None
        assert limiter.take("trade", "ip:10.0.0.1") is not None, "the stored bucket is spent"
        assert limiter.take("trade", "ip:10.0.0.2") is not None, "no room, so no admission"
        assert limiter.size == 1
        assert limiter.take("trade", "ip:10.0.0.1") is not None, (
            "the stored client's answer is unchanged"
        )

    def test_capacity_returns_when_the_oldest_window_expires(self) -> None:
        now = [0.0]
        limiter = RateLimiter({"trade": 10}, clock=lambda: now[0], max_keys=2)

        assert limiter.take("trade", "ip:10.0.0.1") is None
        assert limiter.take("trade", "ip:10.0.0.2") is None
        assert limiter.take("trade", "ip:10.0.0.3") is not None

        now[0] = 61.0
        assert limiter.take("trade", "ip:10.0.0.3") is None, "expired windows are reclaimable"

    def test_the_saturation_wait_points_at_expiry(self) -> None:
        now = [10.0]
        limiter = RateLimiter({"trade": 10}, clock=lambda: now[0], max_keys=1)

        assert limiter.take("trade", "ip:10.0.0.1") is None
        wait = limiter.take("trade", "ip:10.0.0.2")
        assert wait is not None and 1 <= wait <= 61

    def test_a_capacity_below_one_is_refused_at_construction(self) -> None:
        with pytest.raises(ValueError):
            RateLimiter({"trade": 1}, max_keys=0)


class TestIdentityAndGrouping:
    def test_the_account_is_the_identity_when_a_token_is_present(self) -> None:
        settings = Settings(secret_key=SECRET)
        pair = issue_tokens(settings, "user-1")
        scope = _scope([(b"authorization", f"Bearer {pair.access_token}".encode())])

        assert client_identity(scope, settings) == "account:user-1"  # type: ignore[arg-type]

    def test_an_anonymous_request_falls_back_to_the_address(self) -> None:
        settings = Settings(secret_key=SECRET)
        assert client_identity(_scope(), settings) == "ip:203.0.113.9"  # type: ignore[arg-type]

    def test_a_forged_token_falls_back_to_the_address(self) -> None:
        settings = Settings(secret_key=SECRET)
        scope = _scope([(b"authorization", b"Bearer not-a-real-token")])

        assert client_identity(scope, settings) == "ip:203.0.113.9"  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("method", "path", "expected"),
        [
            ("POST", "/auth/login", "auth"),
            ("PATCH", "/admin/users/1/status", "admin"),
            ("POST", "/orders", "trade"),
            ("DELETE", "/orders/abc", "trade"),
            ("PATCH", "/orders/abc", "trade"),
            ("PUT", "/orders/positions/p1/protection", "trade"),
            ("POST", "/positions/p1/close", "trade"),
            ("POST", "/market/quote", "trade"),
            ("POST", "/accounts/a1/deposits", "trade"),
            ("POST", "/accounts/a1/withdrawals", "trade"),
            ("POST", "/admin/deposits/d1/approve", "admin"),
            ("POST", "/admin/accounts/a1/adjustments", "admin"),
            ("GET", "/orders", "general"),
            ("GET", "/accounts/1/risk", "general"),
        ],
    )
    def test_requests_are_grouped_by_intent(self, method: str, path: str, expected: str) -> None:
        assert request_group(method, path) == expected

    def test_a_mutation_on_an_unlisted_path_is_never_general(self) -> None:
        """The rule is the method, so a route added later cannot fall through."""
        assert request_group("POST", "/something/new") == "trade"
        assert request_group("DELETE", "/something/new") == "trade"


class TestHttpsDetection:
    async def test_a_direct_tls_request_is_https(self) -> None:
        settings = Settings(secret_key=SECRET, hsts_enabled=True)
        headers = await _headers_for(settings, _scope(scheme="https"))

        assert "strict-transport-security" in headers

    async def test_a_trusted_proxy_may_assert_https(self) -> None:
        settings = Settings(secret_key=SECRET, hsts_enabled=True, trusted_proxies=("10.0.0.0/8",))
        headers = await _headers_for(
            settings,
            _scope([(b"x-forwarded-proto", b"https")], client=("10.1.2.3", 40000)),
        )

        assert "strict-transport-security" in headers

    async def test_an_untrusted_peer_cannot_assert_https(self) -> None:
        settings = Settings(secret_key=SECRET, hsts_enabled=True, trusted_proxies=("10.0.0.0/8",))
        headers = await _headers_for(
            settings,
            _scope([(b"x-forwarded-proto", b"https")], client=("203.0.113.9", 40000)),
        )

        assert "strict-transport-security" not in headers

    async def test_no_trusted_proxies_means_no_forwarded_headers_are_believed(self) -> None:
        settings = Settings(secret_key=SECRET, hsts_enabled=True)
        headers = await _headers_for(
            settings,
            _scope([(b"x-forwarded-proto", b"https")], client=("127.0.0.1", 40000)),
        )

        assert "strict-transport-security" not in headers

    async def test_hsts_does_not_commit_subdomains(self) -> None:
        settings = Settings(secret_key=SECRET, hsts_enabled=True, hsts_max_age_seconds=600)
        headers = await _headers_for(settings, _scope(scheme="https"))

        assert headers["strict-transport-security"] == "max-age=600"


class TestContentSecurityPolicy:
    async def test_the_socket_origin_is_this_application(self) -> None:
        settings = Settings(secret_key=SECRET)
        headers = await _headers_for(
            settings, _scope([(b"host", b"app.example:8000")], scheme="http")
        )

        policy = headers["content-security-policy"]
        assert "connect-src 'self' ws://app.example:8000" in policy
        assert "wss:" not in policy

    async def test_the_socket_origin_uses_tls_when_the_page_did(self) -> None:
        settings = Settings(secret_key=SECRET)
        headers = await _headers_for(
            settings, _scope([(b"host", b"app.example:8000")], scheme="https")
        )

        assert "connect-src 'self' wss://app.example:8000" in headers["content-security-policy"]

    async def test_an_unusable_host_falls_back_to_self_only(self) -> None:
        """The Host header is client-supplied, so it is validated before it reaches a policy."""
        settings = Settings(secret_key=SECRET)
        headers = await _headers_for(settings, _scope([(b"host", b"evil.example; script-src *")]))

        assert headers["content-security-policy"].endswith("connect-src 'self'")

    async def test_the_policy_still_allows_the_dashboards_own_resources(self) -> None:
        settings = Settings(secret_key=SECRET)
        headers = await _headers_for(settings, _scope([(b"host", b"app.example")]))

        policy = headers["content-security-policy"]
        assert "script-src 'self'" in policy
        assert "style-src 'self' 'unsafe-inline'" in policy
        assert "font-src 'self' data:" in policy
