"""Runtime configuration, read from the environment.

The secret key deserves a note. There is no hardcoded default, and the fallback is a
**random key generated at startup** rather than a fixed development one. A fixed
default is the more convenient choice and the reason so many deployments ship with a
signing key that is public knowledge: it works, nothing warns you, and the failure is
invisible until someone forges a token.

Generating a random one instead makes forgetting loud in exactly the right way --
tokens stop working across restarts, which is annoying in development and impossible to
miss before deployment, while never being *insecure*.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["Settings"]

_DEFAULT_DB = Path("data") / "tengine.db"
_DEFAULT_JOURNAL = Path("data") / "journal" / "events.jsonl"
_DEFAULT_MARKET_STORE = Path("data") / "market.duckdb"
_DEFAULT_WEB_ROOT = Path("clients") / "web" / "dist"
_MIN_SECRET_BYTES = 32


def _env(name: str, default: str) -> str:
    return os.environ.get(f"TENGINE_{name}", default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(f"TENGINE_{name}")
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise ValueError(f"TENGINE_{name} must be an integer, got {raw!r}") from error


def _trusted_proxies() -> tuple[str, ...]:
    raw = os.environ.get("TENGINE_TRUSTED_PROXIES", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _secret() -> str:
    configured = os.environ.get("TENGINE_SECRET_KEY")
    if configured:
        return configured
    # Ephemeral: every restart invalidates existing tokens. Loud, but never insecure.
    return secrets.token_urlsafe(48)


@dataclass(frozen=True, slots=True)
class Settings:
    """Everything the app needs to start."""

    secret_key: str = field(default_factory=_secret)
    algorithm: str = "HS256"
    admin_registration_key: str = field(default_factory=lambda: _env("ADMIN_REGISTRATION_KEY", ""))
    """Server-only shared secret required to create administrator accounts."""

    access_token_minutes: int = field(default_factory=lambda: _env_int("ACCESS_TOKEN_MINUTES", 30))
    refresh_token_days: int = field(default_factory=lambda: _env_int("REFRESH_TOKEN_DAYS", 14))

    database_path: Path = field(default_factory=lambda: Path(_env("DATABASE", str(_DEFAULT_DB))))
    database_url: str | None = field(
        default_factory=lambda: _env("DATABASE_URL", "").strip() or None
    )
    journal_path: Path = field(default_factory=lambda: Path(_env("JOURNAL", str(_DEFAULT_JOURNAL))))
    journal_sync_on_append: bool = field(
        default_factory=lambda: _env("JOURNAL_SYNC_ON_APPEND", "1") == "1"
    )
    """Fsync each accepted journal input/output batch before acknowledging it.

    Disable only for disposable local benchmarks; production defaults to durable writes.
    """

    seed_deposit: str = field(default_factory=lambda: _env("SEED_DEPOSIT", "0"))
    """Optional opening credit for a newly registered account, in base currency units.

    Shared demo deployments start unfunded. An administrator or an explicit test/development
    configuration may opt into a positive opening credit; zero never creates a ledger posting.
    """

    symbols: tuple[str, ...] = ("BTCUSD", "ETHUSD", "UKOIL", "US30", "USOIL", "XAGUSD", "XAUUSD")
    """The instrument universe. Phase 5 replaces this with a real provider listing."""

    quotes_require_admin: bool = field(
        default_factory=lambda: _env("QUOTES_REQUIRE_ADMIN", "0") == "1"
    )
    """Whether hand-injected quotes are admin-only.

    Off by default so the local demo is usable by anyone who registers. On a shared
    deployment it should be on: an injected quote moves the market for every account,
    so it lets one user fill another user's resting orders."""

    internal_matching: bool = field(default_factory=lambda: _env("INTERNAL_MATCHING", "0") == "1")
    """Whether orders from different demo accounts may execute against each other.

    Disabled by default: every account executes against the configured outside-market
    liquidity source. Enable explicitly only when peer-to-peer paper matching is desired.
    """

    feed: str = field(default_factory=lambda: _env("FEED", "none").lower())
    """Which market data source to run: ``none``, ``synthetic``, ``binance``, ``alpaca``.

    ``none`` in tests, which drive every market event by hand -- a background feed
    filling orders mid-assertion is the nondeterminism the engine design exists to
    avoid. ``synthetic`` keeps a deployed demo alive without an external dependency.
    """

    feed_interval_seconds: float = 1.0

    market_store_path: Path = field(
        default_factory=lambda: Path(_env("MARKET_STORE", str(_DEFAULT_MARKET_STORE)))
    )
    """DuckDB file for market history. Separate from the SQLite transactional store --
    scanning months of bars is a columnar workload (ADR-0001)."""

    record_market_data: bool = field(default_factory=lambda: _env("RECORD_MARKET_DATA", "0") == "1")
    """Whether the pump writes every event to the columnar store as it passes."""

    staleness_threshold_seconds: int = field(
        default_factory=lambda: _env_int("STALENESS_SECONDS", 30)
    )

    alpaca_key: str = field(default_factory=lambda: _env("ALPACA_KEY", ""))
    alpaca_secret: str = field(default_factory=lambda: _env("ALPACA_SECRET", ""))

    margin_watch: bool = field(default_factory=lambda: _env("MARGIN_WATCH", "1") == "1")
    """Whether the margin heartbeat runs.

    On by default -- an account can be liquidated by a price it never traded at, so
    without the sweep a margin call would never fire. Tests turn it off and drive
    ``MarginWatch.sweep()`` by hand, because a background task deciding to liquidate
    mid-assertion is exactly the nondeterminism the engine design exists to avoid."""

    margin_interval_seconds: float = 0.5
    """The heartbeat, per the architecture spec."""

    web_root: Path = field(default_factory=lambda: Path(_env("WEB_ROOT", str(_DEFAULT_WEB_ROOT))))
    """Where the built dashboard lives. Served from this app when the directory exists.

    One process and one origin, deliberately. A separately hosted frontend would mean
    CORS configuration, a second deployment, and a second thing that can be pointed at
    the wrong backend — for a bundle that is a few hundred kilobytes of static files the
    API is already serving requests for. In development Vite proxies to this app
    instead, which keeps the same-origin assumption true on both sides.
    """

    default_account_mode: str = field(default_factory=lambda: _env("ACCOUNT_MODE", "MARGIN"))
    """Account mode for newly registered accounts. Only ``MARGIN`` is supported: the demo
    contract runs every account at fixed 1:300 leverage, and ``__post_init__`` refuses
    any other value rather than letting a deployment start in an untested mode."""

    # ---- request hardening ---------------------------------------------------

    rate_limit_enabled: bool = field(default_factory=lambda: _env("RATE_LIMIT", "1") == "1")
    """Whether per-client request budgets are enforced.

    On by default. A demo left open to the internet is exactly where an unbounded login
    endpoint becomes a credential-stuffing target, so the safe setting is the default
    one and turning it off is an explicit decision.
    """

    rate_limit_general_per_minute: int = field(
        default_factory=lambda: _env_int("RATE_LIMIT_GENERAL_PER_MINUTE", 1200)
    )
    """Reads and everything unrecognised. Generous: the dashboard polls a few endpoints."""

    rate_limit_auth_per_minute: int = field(
        default_factory=lambda: _env_int("RATE_LIMIT_AUTH_PER_MINUTE", 600)
    )
    """Sign-in, registration and refresh, keyed by client address (no account yet).

    The default is sized for a shared demo and for the automated suite, which registers
    hundreds of accounts from one address in a few minutes. A deployment exposed to the
    internet should lower it: 20-60 per minute is the useful range there.
    """

    rate_limit_trade_per_minute: int = field(
        default_factory=lambda: _env_int("RATE_LIMIT_TRADE_PER_MINUTE", 300)
    )
    """Order placement, cancellation, amendment, close, and hand-injected quotes.

    Keyed by account once the request is authenticated, so one busy trader cannot spend
    another's budget and a client cannot reset its limit by changing address.
    """

    rate_limit_admin_per_minute: int = field(
        default_factory=lambda: _env_int("RATE_LIMIT_ADMIN_PER_MINUTE", 240)
    )
    """Administrator routes, keyed by administrator account."""

    max_request_bytes: int = field(default_factory=lambda: _env_int("MAX_REQUEST_BYTES", 1_048_576))
    """Largest accepted request body, in bytes. Zero disables the check.

    This API takes JSON documents measured in kilobytes; a megabyte is already two
    orders of magnitude of headroom. The limit exists so a large upload cannot be used
    to exhaust memory before any handler decides whether it is wanted.
    """

    trusted_proxies: tuple[str, ...] = field(default_factory=_trusted_proxies)
    """Addresses (or CIDR ranges) whose ``X-Forwarded-Proto`` may be believed.

    Empty by default, which means no proxy is trusted and only a TLS termination by
    this process counts. The header is client-supplied: honouring it unconditionally
    would let a plain-HTTP request claim to be HTTPS, which is how a deployment ends up
    sending HSTS for a host that cannot serve it.
    """

    hsts_enabled: bool = field(default_factory=lambda: _env("HSTS", "0") == "1")
    """Whether to send Strict-Transport-Security, and only over HTTPS.

    Off by default. Emitting it from a plain-HTTP host pins the browser to a scheme that
    host does not serve, which turns a working local setup into an unreachable one."""

    hsts_max_age_seconds: int = field(
        default_factory=lambda: _env_int("HSTS_MAX_AGE_SECONDS", 31_536_000)
    )

    def __post_init__(self) -> None:
        # RFC 7518 §3.2 puts the floor for HS256 at the hash output size. PyJWT only
        # warns below it; a warning about a weak signing key is the kind of thing that
        # scrolls past in a startup log, so this refuses to start instead.
        if len(self.secret_key.encode()) < _MIN_SECRET_BYTES:
            raise ValueError(
                f"TENGINE_SECRET_KEY must be at least {_MIN_SECRET_BYTES} bytes for "
                f"{self.algorithm} (RFC 7518 §3.2); got {len(self.secret_key.encode())}. "
                f'Generate one with: python -c "import secrets; '
                f'print(secrets.token_urlsafe(48))"'
            )
        if self.database_url is not None and not self.database_url.startswith(
            (
                "postgresql://",
                "postgresql+asyncpg://",
                "postgres://",
                "sqlite://",
                "sqlite+aiosqlite://",
            )
        ):
            raise ValueError("TENGINE_DATABASE_URL must be a PostgreSQL or SQLite async URL")
        if self.access_token_minutes < 1 or self.refresh_token_days < 1:
            raise ValueError("token lifetimes must be at least one unit")
        if self.feed not in ("none", "synthetic", "binance", "alpaca", "biquote"):
            raise ValueError(
                f"TENGINE_FEED must be none, synthetic, binance, alpaca or biquote; got {self.feed!r}"
            )
        if self.default_account_mode.upper() != "MARGIN":
            raise ValueError("demo accounts use MARGIN mode with fixed 1:300 leverage")
        if self.feed == "alpaca" and not (self.alpaca_key and self.alpaca_secret):
            raise ValueError("the alpaca feed needs TENGINE_ALPACA_KEY and TENGINE_ALPACA_SECRET")
        for name in (
            "rate_limit_general_per_minute",
            "rate_limit_auth_per_minute",
            "rate_limit_trade_per_minute",
            "rate_limit_admin_per_minute",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"TENGINE_{name.upper()} cannot be negative")
        if self.max_request_bytes != 0 and self.max_request_bytes < 256:
            raise ValueError(
                "TENGINE_MAX_REQUEST_BYTES must be at least 256 bytes, or 0 to disable "
                "the limit; a smaller ceiling would refuse every authenticated request"
            )
        if self.hsts_max_age_seconds < 0:
            raise ValueError("TENGINE_HSTS_MAX_AGE_SECONDS cannot be negative")
        for entry in self.trusted_proxies:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as error:
                raise ValueError(
                    f"TENGINE_TRUSTED_PROXIES entry {entry!r} is not an IP address or CIDR range"
                ) from error

    @property
    def secret_is_ephemeral(self) -> bool:
        """Whether the deployment left the signing key unconfigured.

        Reports on the *environment*, not on this object, so it is also true when a key
        is passed explicitly in a test. That is the intended reading: the warning is
        about deployment configuration, and a test process has no deployment.
        """
        return not os.environ.get("TENGINE_SECRET_KEY")
