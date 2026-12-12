"""Contracts of the HTTP hardening middleware, driven without an HTTP client.

Two behaviours are worth testing at this level rather than through the API:

* the **streamed** body limit, because a client that omits ``Content-Length`` is exactly
  the case the header check cannot see, and an ASGI test client always sets it;
* the limiter's window arithmetic, because a fixed window is easy to get subtly wrong
  (off by one, or refusing the first request after the window rolls) and a clock stub
  makes the boundary explicit.

Everything else -- status codes, headers, readiness -- is exercised over the real
application in ``tests/integration/test_hardening.py``.
"""

from __future__ import annotations

import pytest

from tengine.api.config import Settings
from tengine.api.middleware import (
    BodySizeLimitMiddleware,
    RateLimiter,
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


def _scope(headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, object]:
    return {
        "type": "http",
        "method": "POST",
        "path": "/orders",
        "headers": headers or [],
    }


class TestBodySizeLimit:
    async def test_a_declared_length_over_the_ceiling_is_refused_before_reading(self) -> None:
        reader = BodyReader()
        recorder = Recorder()
        middleware = BodySizeLimitMiddleware(reader, max_bytes=1024)

        await middleware(_scope([(b"content-length", b"1048576")]), _unused, recorder)  # type: ignore[arg-type]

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


class TestIdentityAndGrouping:
    def test_the_account_is_the_identity_when_a_token_is_present(self) -> None:
        settings = Settings(secret_key=SECRET)
        pair = issue_tokens(settings, "user-1")
        scope = _scope([(b"authorization", f"Bearer {pair.access_token}".encode())])

        assert client_identity(scope, settings) == "account:user-1"  # type: ignore[arg-type]

    def test_an_anonymous_request_falls_back_to_the_address(self) -> None:
        settings = Settings(secret_key=SECRET)
        scope = _scope()
        scope["client"] = ("203.0.113.9", 51000)

        assert client_identity(scope, settings) == "ip:203.0.113.9"  # type: ignore[arg-type]

    def test_a_forged_token_falls_back_to_the_address(self) -> None:
        settings = Settings(secret_key=SECRET)
        scope = _scope([(b"authorization", b"Bearer not-a-real-token")])
        scope["client"] = ("203.0.113.9", 51000)

        assert client_identity(scope, settings) == "ip:203.0.113.9"  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("method", "path", "expected"),
        [
            ("POST", "/auth/login", "auth"),
            ("PATCH", "/admin/users/1/status", "admin"),
            ("POST", "/orders", "trade"),
            ("DELETE", "/orders/abc", "trade"),
            ("POST", "/positions/p1/close", "trade"),
            ("POST", "/market/quote", "trade"),
            ("GET", "/orders", "general"),
            ("GET", "/accounts/1/risk", "general"),
        ],
    )
    def test_requests_are_grouped_by_intent(self, method: str, path: str, expected: str) -> None:
        assert request_group(method, path) == expected


async def _unused(*args: object) -> dict[str, object]:
    """A receive callable for cases where the body is never read."""
    return {"type": "http.disconnect"}
