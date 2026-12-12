"""HTTP hardening: rate limiting, body size limits, and security headers.

Three concerns, one file, because they share the same shape: something that must be
true of **every** request and cannot be left to individual handlers. A router that
remembers to check its own rate limit is a router that eventually forgets; these run
before routing, so a new endpoint inherits them without being written for them.

Rate limiting
-------------
A fixed-window counter per ``(group, identity)``. Fixed windows are less precise than a
sliding log -- a client can spend its whole budget at the end of one window and again
at the start of the next -- but they are O(1) in memory per client instead of O(requests),
and the thing this protects against is bulk abuse rather than a precisely shaped burst.

The identity is the **account** when the request carries a valid access token, and the
client address otherwise. That choice matters twice:

* a shared office behind one NAT address does not throttle itself out of the API because
  one of its users is busy, and
* a single account cannot escape its budget by reconnecting from a new address.

Anonymous requests -- sign-in, registration, refresh -- can only be keyed by address,
because no account is known yet. That is the standard arrangement and its standard
weakness: one host can spend the anonymous budget on behalf of everyone behind it.

Bounded memory, and what happens at the limit
---------------------------------------------
The bucket table has a hard ceiling. When it is reached and no window has expired, a
new identity is **refused** rather than admitted: dropping somebody else's bucket to
make room would let an attacker rotate identities and erase their own usage, which is
the one bypass this design must not have. Existing clients keep their buckets and their
budget, so the cost of saturation falls on callers the table has never seen.

That is a deliberate trade. Fail-closed means a flood of novel addresses can deny
service to other novel addresses for up to one window; fail-open means the table grows
without bound and the process dies, which denies service to everyone, permanently. The
wait returned in that state is the time until the oldest bucket expires, which is when
capacity actually returns.

Process-local by design
-----------------------
The counters live in this process. The deployment is one API process holding the engine
in memory (ADR-0009), so a process-local counter is a complete answer *for this
architecture*. It stops being one the moment a second API process exists, and the
single-writer advisory lock (ADR-0014) is what prevents that. If the architecture ever
changes, this must move to Redis or to a database counter -- noted here rather than
discovered in an incident.

Body size limits
----------------
The declared ``Content-Length`` is checked first, because rejecting a 500 MB upload
without reading it is the whole point. That check alone is not enough: a chunked request
declares nothing, so the receive channel is counted as well and aborts once the ceiling
is crossed. Without the second check the limit would be advisory, and the obvious
adversary is somebody who omits the header.

Security headers
----------------
The content security policy is written for **this** bundle: a Vite production build
serving same-origin module scripts, a Tailwind stylesheet, and React's inline ``style``
attributes. That last one is why ``style-src`` allows ``'unsafe-inline'`` -- without it
every inline style silently disappears, which looks like a CSS bug and is really a policy
one. ``script-src`` stays strict at ``'self'``: there is no inline script in the built
bundle, and keeping that true is worth more than the convenience of relaxing it.

HSTS is opt-in and conditional. Sending it from a plain-HTTP development server would
pin the browser to HTTPS for a host that does not speak it, which is how a local setup
becomes unreachable. It is emitted only when the deployment says it terminates TLS
(``TENGINE_HSTS=1``) *and* the request itself arrived over HTTPS.

"Arrived over HTTPS" needs care behind a proxy, because ``X-Forwarded-Proto`` is a
header anyone can send. It is honoured only when the **direct peer** is in
``TENGINE_TRUSTED_PROXIES``; otherwise the claim is ignored and the request is treated
as plain HTTP. Empty by default, which means no proxy is trusted and only a genuine TLS
termination by this process counts. ``includeSubDomains`` is deliberately absent: it
commits every subdomain to HTTPS, and this service cannot know whether they do.
"""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tengine.api.config import Settings
from tengine.api.security import ACCESS, TokenError, decode_token

__all__ = [
    "BodySizeLimitMiddleware",
    "RateLimitMiddleware",
    "RateLimiter",
    "SecurityHeadersMiddleware",
    "request_group",
]

_WINDOW_SECONDS: Final = 60.0
_RETRY_AFTER_SECONDS: Final = "60"

_EXEMPT_PATHS: Final = frozenset({"/health", "/readyz"})
"""Probes are never rate limited.

A health check that can be throttled is a health check that reports a healthy service as
dead during exactly the incident it exists to report.
"""


_MUTATING_METHODS: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})
"""Methods that change something. Everything else is a read.

Classifying by method rather than by an allow-list of known routes is the difference
between a rule and a habit. A new endpoint -- a deposit request, a withdrawal, an
administrator adjustment -- inherits the tighter budget the day it is registered,
without anybody remembering to add it here. The general budget then means exactly one
thing: a read.
"""


def request_group(method: str, path: str) -> str:
    """Which budget a request draws on.

    ``auth`` and ``admin`` are matched by prefix and win over the method, because those
    paths have their own budgets. Everything else that mutates is ``trade``, which is
    the group covering orders, cancels, amendments, closes, position protection, quote
    injection, deposit and withdrawal requests, and administrator financial decisions.
    A read -- and only a read -- falls back to ``general``.
    """
    if path.startswith("/auth"):
        return "auth"
    if path.startswith("/admin"):
        return "admin"
    if method.upper() in _MUTATING_METHODS:
        return "trade"
    return "general"


@dataclass(slots=True)
class _Bucket:
    """One client's usage inside the current window."""

    window_start: float
    count: int


class RateLimiter:
    """Fixed-window counters. Synchronous, so a check cannot interleave with another."""

    __slots__ = ("_buckets", "_clock", "_max_keys", "limits")

    def __init__(
        self,
        limits: Mapping[str, int],
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 20_000,
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be at least 1")
        self.limits = dict(limits)
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._clock = clock
        self._max_keys = max_keys

    @property
    def size(self) -> int:
        """How many buckets are stored. Never above ``max_keys``."""
        return len(self._buckets)

    def take(self, group: str, identity: str, *, window: float = _WINDOW_SECONDS) -> int | None:
        """Record one request. Returns the Retry-After seconds, or None if allowed.

        Returning the wait rather than a boolean is what makes the 429 useful: a client
        told "come back in 12 seconds" can back off correctly, and one told only "no"
        retries immediately and stays blocked.
        """
        limit = self.limits.get(group, 0)
        if limit <= 0:
            return None

        now = self._clock()
        key = (group, identity)
        bucket = self._buckets.get(key)

        if bucket is not None and now - bucket.window_start < window:
            if bucket.count >= limit:
                remaining = window - (now - bucket.window_start)
                return max(1, int(remaining) + 1)
            bucket.count += 1
            return None

        # A new client, or one whose window has rolled over: either way it needs a slot.
        if bucket is None and len(self._buckets) >= self._max_keys:
            self._evict_expired(now, window)
            if len(self._buckets) >= self._max_keys:
                # Full of live windows. Refusing is the bounded answer; evicting a live
                # bucket would hand an attacker a way to erase its own usage.
                return self._saturation_wait(now, window)

        if bucket is None:
            self._buckets[key] = _Bucket(window_start=now, count=1)
        else:
            bucket.window_start = now
            bucket.count = 1
        return None

    def _evict_expired(self, now: float, window: float) -> None:
        """Drop finished windows, which cost nothing to forget."""
        stale = [
            key for key, bucket in self._buckets.items() if now - bucket.window_start >= window
        ]
        for key in stale:
            del self._buckets[key]

    def _saturation_wait(self, now: float, window: float) -> int:
        """Seconds until capacity can return: when the oldest stored window expires."""
        if not self._buckets:
            return 1
        oldest = min(bucket.window_start for bucket in self._buckets.values())
        return max(1, int(window - (now - oldest)) + 1)

    def reset(self) -> None:
        """Forget every counter. Used by tests between scenarios."""
        self._buckets.clear()


def client_identity(scope: Scope, settings: Settings) -> str:
    """The account when the caller is authenticated, otherwise the client address."""
    for name, value in scope.get("headers", ()):
        if name != b"authorization":
            continue
        raw = value.decode("latin-1")
        scheme, _, token = raw.partition(" ")
        if scheme.lower() != "bearer" or not token:
            continue
        try:
            claims = decode_token(settings, token, expected=ACCESS)
        except TokenError:
            break  # expired or forged: fall through to the address
        return f"account:{claims.user_id}"

    client = scope.get("client")
    host = client[0] if client else "unknown"
    return f"ip:{host}"


async def _send_json(
    send: Send, status_code: int, payload: dict[str, object], headers: dict[str, str]
) -> None:
    import json

    body = json.dumps(payload).encode()
    raw_headers = [(b"content-type", b"application/json")]
    raw_headers.extend((name.lower().encode(), value.encode()) for name, value in headers.items())
    raw_headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": status_code, "headers": raw_headers})
    await send({"type": "http.response.body", "body": body})


class RateLimitMiddleware:
    """Refuse a request with 429 once its group budget is spent."""

    def __init__(self, app: ASGIApp, *, limiter: RateLimiter, settings: Settings) -> None:
        self.app = app
        self._limiter = limiter
        self._settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # WebSocket and lifespan scopes have no request/response pair to limit here;
            # the handshake that opens a socket is an ordinary HTTP request and is
            # counted there.
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "/").rstrip("/") or "/"
        if path in _EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        group = request_group(scope.get("method", "GET"), path)
        retry_after = self._limiter.take(group, client_identity(scope, self._settings))
        if retry_after is not None:
            await _send_json(
                send,
                429,
                {
                    "detail": (
                        f"rate limit exceeded for {group} requests; retry after "
                        f"{retry_after} seconds"
                    ),
                    "limit_group": group,
                    "retry_after_seconds": retry_after,
                },
                {"retry-after": str(retry_after)},
            )
            return

        await self.app(scope, receive, send)


class _BodyTooLarge(Exception):
    """Raised from the wrapped receive channel once the ceiling is crossed."""


class BodySizeLimitMiddleware:
    """Refuse an oversized request body with 413, declared or streamed."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._max_bytes <= 0:
            await self.app(scope, receive, send)
            return

        for name, value in scope.get("headers", ()):
            if name != b"content-length":
                continue
            try:
                declared = int(value)
            except ValueError:
                break  # malformed header: the stream counter below still applies
            if declared > self._max_bytes:
                await self._refuse(send, self._max_bytes)
                return

        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    raise _BodyTooLarge
            return message

        async def watching_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, watching_send)
        except _BodyTooLarge:
            if started:
                # The handler already began responding, so a 413 cannot be written into
                # a half-sent response. Closing the connection is the honest outcome:
                # the client sees a broken transfer rather than a success.
                return
            await self._refuse(send, self._max_bytes)

    @staticmethod
    async def _refuse(send: Send, max_bytes: int) -> None:
        await _send_json(
            send,
            413,
            {"detail": f"request body exceeds the {max_bytes}-byte limit"},
            {"connection": "close"},
        )


_CSP_BASE: Final = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
)
"""Content security policy for the served dashboard, minus ``connect-src``.

``style-src 'unsafe-inline'`` is required by React's ``style`` attributes and by the
chart library, not by a stylesheet that could be moved to a file. ``script-src`` stays
at ``'self'`` because the built bundle has no inline script.
"""

_HOST_CHARS: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:[]"
)


def _websocket_origin(scope: Scope, *, secure: bool) -> str | None:
    """The dashboard's own WebSocket origin, or None when the Host is unusable.

    ``'self'`` is not a reliable way to name a WebSocket endpoint: browsers have
    historically refused to match ``ws://`` against it, which is why every CSP that
    carries a live stream spells the origin out. Spelling out the *request's* origin --
    rather than ``ws:``/``wss:`` as a scheme -- keeps the policy to one destination.

    The Host header is client-supplied, so it is validated before it reaches a policy:
    an invalid value falls back to ``'self'`` alone, which is safe and only costs the
    live stream on that response. A deployment behind a proxy must preserve the public
    Host header; if it rewrites the Host to an internal name, the WebSocket origin here
    will not match what the browser used, and that proxy needs configuring, not this
    code loosening.
    """
    host: str | None = None
    for name, value in scope.get("headers", ()):
        if name == b"host":
            host = value.decode("latin-1").strip()
    if not host or len(host) > 253 or not set(host) <= _HOST_CHARS:
        return None
    return f"{'wss' if secure else 'ws'}://{host}"


def _content_security_policy(scope: Scope, *, secure: bool) -> str:
    origin = _websocket_origin(scope, secure=secure)
    connect = f"'self' {origin}" if origin else "'self'"
    return f"{_CSP_BASE}connect-src {connect}"


class SecurityHeadersMiddleware:
    """Attach the defensive response headers to every response.

    Outermost in the stack on purpose: a 413 from the body limiter and a 429 from the
    rate limiter are responses too, and a browser that renders one still benefits from
    ``nosniff``.
    """

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app = app
        self._settings = settings
        self._trusted = tuple(
            ipaddress.ip_network(entry, strict=False) for entry in settings.trusted_proxies
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        secure = _is_https(scope, self._trusted)

        async def hardened_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                _append_headers(
                    message,
                    self._settings,
                    secure=secure,
                    policy=_content_security_policy(scope, secure=secure),
                )
            await send(message)

        await self.app(scope, receive, hardened_send)


def _is_https(
    scope: Scope, trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    """Whether this request really arrived over TLS.

    Two sources, in order of trustworthiness: the transport scheme, which the server
    itself set, and ``X-Forwarded-Proto``, which any client can send. The header is
    believed only when the direct peer is a configured proxy -- otherwise a plain-HTTP
    request could claim to be HTTPS and make this service emit HSTS for a host that
    cannot serve it.
    """
    if scope.get("scheme") == "https":
        return True
    if not trusted_proxies or not _peer_is_trusted(scope, trusted_proxies):
        return False
    for name, value in scope.get("headers", ()):
        if name == b"x-forwarded-proto":
            claimed = value.decode("latin-1").split(",")[0].strip().lower()
            return bool(claimed == "https")
    return False


def _peer_is_trusted(
    scope: Scope, trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    client = scope.get("client")
    if not client:
        return False
    try:
        address = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    return any(address in network for network in trusted_proxies)


def _append_headers(message: Message, settings: Settings, *, secure: bool, policy: str) -> None:
    headers: list[tuple[bytes, bytes]] = list(message.get("headers", []))

    def add(name: str, value: str) -> None:
        key = name.lower().encode()
        if any(existing == key for existing, _ in headers):
            return  # the handler set it deliberately; do not fight it
        headers.append((key, value.encode()))

    add("X-Content-Type-Options", "nosniff")
    add("Referrer-Policy", "same-origin")
    add("X-Frame-Options", "DENY")
    add("Content-Security-Policy", policy)
    add("Cross-Origin-Opener-Policy", "same-origin")
    add("Permissions-Policy", "geolocation=(), microphone=(), camera=()")

    if settings.hsts_enabled and secure:
        # No includeSubDomains. It binds every subdomain of this host to HTTPS, and this
        # service has no way to know whether they all serve it.
        add("Strict-Transport-Security", f"max-age={settings.hsts_max_age_seconds}")

    message["headers"] = headers
