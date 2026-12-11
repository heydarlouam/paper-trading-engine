"""Registration, login, and token refresh.

Registration does three things atomically: creates the user, opens an account, and
funds it through a ``FundsDeposited`` event. The deposit goes through the engine rather
than being written straight into the balance cache, because a balance with no posting
behind it is unauditable -- and it would be the very first row in the ledger, which is
a bad place to start making exceptions.
"""

from __future__ import annotations

import hmac
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.config import Settings
from tengine.api.deps import get_current_user, get_gate, get_runner, get_session, get_settings
from tengine.api.schemas import (
    AdminRegistration,
    Credentials,
    RefreshRequest,
    Registration,
    TokenOut,
    UserOut,
)
from tengine.api.security import (
    REFRESH,
    TokenError,
    decode_token,
    hash_password,
    issue_tokens,
    needs_rehash,
    verify_password,
)
from tengine.core.clock import LiveClock
from tengine.core.events import AccountId, FundsDeposited
from tengine.core.fixed import Money
from tengine.persistence.models import Account, User
from tengine.persistence.repositories import AuthRepository
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner

router = APIRouter(prefix="/auth", tags=["auth"])

_UNPROCESSABLE = 422

_clock = LiveClock()

_BAD_CREDENTIALS = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="incorrect email or password",
)


@router.post("/register", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
async def register(
    body: Registration,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    runner: EngineRunner = Depends(get_runner),
    gate: RiskGate = Depends(get_gate),
) -> TokenOut:
    users = AuthRepository(session)

    if await users.email_taken(body.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="that email is already registered"
        )

    mode = (body.mode or settings.default_account_mode).upper()
    if mode != "MARGIN":
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail="all demo accounts use MARGIN mode with fixed 1:300 leverage",
        )

    now = _clock.now_ns()
    user = User(
        id=uuid.uuid4().hex,
        email=body.email.lower(),
        password_hash=hash_password(body.password),
        is_admin=False,
        created_at_ns=now,
    )
    account = Account(
        id=uuid.uuid4().hex,
        user_id=user.id,
        name=body.account_name,
        base_currency="USD",
        mode=mode,
        created_at_ns=now,
    )
    # The gate screens orders from an in-memory set rather than a per-order query, so a
    # new account has to be announced to it or its first margin order would be judged as
    # a cash account's.
    gate.register_account(AccountId(account.id), is_margin=mode == "MARGIN")

    session.add_all([user, account])
    # Flushed before the deposit so the ledger's foreign key to accounts is satisfied
    # when the runner writes the posting.
    await session.flush()
    await session.commit()

    opening_balance = Money.parse(settings.seed_deposit)
    if opening_balance.is_positive:
        await runner.submit(
            FundsDeposited(
                ts_ns=now,
                account_id=AccountId(account.id),
                amount=opening_balance,
                reference="opening balance",
            )
        )

    return _tokens(settings, user.id)


@router.post("/admin/register", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
async def register_admin(
    body: AdminRegistration,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    runner: EngineRunner = Depends(get_runner),
    gate: RiskGate = Depends(get_gate),
) -> TokenOut:
    """Create an administrator only with the secret configured on the server."""
    configured_key = settings.admin_registration_key
    if not configured_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="administrator registration is not configured",
        )
    if not hmac.compare_digest(body.registration_key, configured_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid administrator registration key",
        )

    users = AuthRepository(session)
    if await users.email_taken(body.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="that email is already registered"
        )

    mode = (body.mode or settings.default_account_mode).upper()
    if mode != "MARGIN":
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail="all demo accounts use MARGIN mode with fixed 1:300 leverage",
        )

    now = _clock.now_ns()
    user = User(
        id=uuid.uuid4().hex,
        email=body.email.lower(),
        password_hash=hash_password(body.password),
        is_admin=True,
        created_at_ns=now,
    )
    account = Account(
        id=uuid.uuid4().hex,
        user_id=user.id,
        name=body.account_name,
        base_currency="USD",
        mode=mode,
        created_at_ns=now,
    )
    gate.register_account(AccountId(account.id), is_margin=True)
    session.add_all([user, account])
    await session.flush()
    await session.commit()

    opening_balance = Money.parse(settings.seed_deposit)
    if opening_balance.is_positive:
        await runner.submit(
            FundsDeposited(
                ts_ns=now,
                account_id=AccountId(account.id),
                amount=opening_balance,
                reference="opening balance",
            )
        )
    return _tokens(settings, user.id)


@router.post("/admin/login", response_model=TokenOut)
async def login_admin(
    body: Credentials,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TokenOut:
    """Authenticate only active administrator accounts."""
    user = await AuthRepository(session).user_by_email(body.email)
    if user is None or not user.is_active:
        hash_password(body.password)
        raise _BAD_CREDENTIALS
    if not verify_password(user.password_hash, body.password) or not user.is_admin:
        raise _BAD_CREDENTIALS
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
    return _tokens(settings, user.id)


@router.post("/login", response_model=TokenOut)
async def login(
    body: Credentials,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TokenOut:
    user = await AuthRepository(session).user_by_email(body.email)

    # The same error and roughly the same work whether the user exists or not: a
    # different response for "no such user" turns login into an account enumerator.
    if user is None or not user.is_active:
        hash_password(body.password)
        raise _BAD_CREDENTIALS
    if not verify_password(user.password_hash, body.password):
        raise _BAD_CREDENTIALS

    if needs_rehash(user.password_hash):
        # Argon2's cost should rise with hardware; a successful login is the one moment
        # the plaintext is available to upgrade the stored hash without asking anyone.
        user.password_hash = hash_password(body.password)

    return _tokens(settings, user.id)


@router.post("/refresh", response_model=TokenOut)
async def refresh(
    body: RefreshRequest,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TokenOut:
    try:
        claims = decode_token(settings, body.refresh_token, expected=REFRESH)
    except TokenError as error:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(error)) from error

    user = await AuthRepository(session).user_by_id(claims.user_id)
    if user is None or not user.is_active:
        raise _BAD_CREDENTIALS

    return _tokens(settings, claims.user_id)


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        is_admin=user.is_admin,
        is_active=user.is_active,
        created_at_ns=user.created_at_ns,
    )


def _tokens(settings: Settings, user_id: str) -> TokenOut:
    pair = issue_tokens(settings, user_id)
    return TokenOut(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        expires_in=pair.expires_in,
    )
