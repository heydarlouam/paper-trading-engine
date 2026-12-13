"""FastAPI dependencies: one session per request, one tenant per session.

The authentication bootstrap is the subtle part. Building a ``TenantContext`` requires
knowing which accounts the user owns, which requires a query -- but the tenancy hook
refuses to run a query on a session that has not declared its scope. The resolution is
a deliberate, narrow sequence:

1. mark the session unscoped,
2. load the user and their accounts (the *authentication* step, before any tenant
   exists),
3. bind the session to the resulting tenant for the rest of the request.

The unscoped window is confined to this module and covers exactly two lookups, both
keyed by the id inside a signed token. Everything downstream sees a bound session.

Sessions are never shared across tasks: ``AsyncSession`` is not concurrency-safe, and a
dependency that yields one per request is the shape FastAPI is built for.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.config import Settings
from tengine.api.security import ACCESS, TokenError, decode_token
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence.models import User
from tengine.persistence.repositories import AuthRepository
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner
from tengine.marketdata.staleness import StalenessTracker
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import bind_tenant

__all__ = [
    "CurrentUser",
    "Tenant",
    "get_books",
    "get_engine",
    "get_equity",
    "get_gate",
    "get_runner",
    "get_session",
    "get_settings",
    "get_staleness",
]

_bearer = HTTPBearer(auto_error=False, description="JWT access token")

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="not authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


def get_settings(request: Request) -> Settings:
    settings = request.app.state.settings
    assert isinstance(settings, Settings)
    return settings


def get_runner(request: Request) -> EngineRunner:
    runner = request.app.state.runner
    assert isinstance(runner, EngineRunner)
    return runner


def get_books(request: Request) -> Bookkeeper:
    """Read-only access to the in-memory books.

    Handlers read from this; only the runner's task writes to it. That is safe because
    a coroutine cannot be pre-empted mid-statement, so a handler either sees the state
    before an event or after it, never halfway through.
    """
    books = request.app.state.books
    assert isinstance(books, Bookkeeper)
    return books


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One session per request, committed on success and rolled back on failure."""
    factory = request.app.state.session_factory
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> User:
    if credentials is None:
        raise _UNAUTHORIZED

    try:
        claims = decode_token(settings, credentials.credentials, expected=ACCESS)
    except TokenError as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(error),
            headers={"WWW-Authenticate": "Bearer"},
        ) from error

    # The authentication window: no tenant exists yet, so this goes through
    # AuthRepository, which marks the session unscoped for the lookup. The key comes
    # from a signed claim, so this reads one row the token already identified.
    user = await AuthRepository(session).user_by_id(claims.user_id)
    if user is None:
        raise _UNAUTHORIZED
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="account is suspended")
    return user


async def get_tenant(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> TenantContext:
    """Resolve the caller's reach, then bind the session to it for the whole request."""
    tenant = await AuthRepository(session).tenant_for(user)
    bind_tenant(session, tenant)
    return tenant


CurrentUser = Depends(get_current_user)
Tenant = Depends(get_tenant)


def get_engine(request: Request) -> EngineState:
    """The engine's read-only query surface, for last-seen quotes and working orders.

    Reading engine state from a handler is safe for the same reason the runner needs no
    lock: a coroutine is not pre-empted mid-statement, so a handler sees the state
    either before or after an event, never partway through one. Handlers must never
    *call* ``apply`` -- that belongs to the runner's task alone.
    """
    runner = get_runner(request)
    return runner.engine


def get_gate(request: Request) -> RiskGate:
    """The pre-trade gate, which also holds each account's margin state."""
    gate = request.app.state.gate
    assert isinstance(gate, RiskGate)
    return gate


def get_equity(request: Request) -> EquityRecorder:
    """The sampled equity curve that performance metrics are computed from."""
    recorder = request.app.state.equity
    assert isinstance(recorder, EquityRecorder)
    return recorder


def get_staleness(request: Request) -> StalenessTracker:
    tracker = request.app.state.staleness
    assert isinstance(tracker, StalenessTracker)
    return tracker
