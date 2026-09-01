"""Password hashing and token issuing.

**Argon2id** for passwords, at the library's defaults. It won the Password Hashing
Competition, it is memory-hard where bcrypt is not, and the ``argon2-cffi`` defaults
are chosen by people who track hardware — picking my own parameters would be
substituting a guess for their maintained one.

**Two token types, and the distinction matters.** An access token is short-lived and
presented on every request, so a leak is bounded by its expiry. A refresh token is
long-lived and presented only to ``/auth/refresh``. Tokens carry a ``type`` claim that
is *checked*, because a refresh token accepted as an access token would silently turn
the short-lived credential into a fortnight-long one.

Tokens are signed, not encrypted: anyone holding one can read the claims. Nothing
confidential goes in them — a user id and an expiry, which the holder already knows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from tengine.api.config import Settings

__all__ = [
    "ACCESS",
    "REFRESH",
    "TokenClaims",
    "TokenError",
    "decode_token",
    "hash_password",
    "issue_tokens",
    "verify_password",
]

ACCESS: Final = "access"
REFRESH: Final = "refresh"

_hasher = PasswordHasher()


class TokenError(Exception):
    """A token that is malformed, expired, or the wrong type."""


def hash_password(password: str) -> str:
    """Argon2id hash, salt included in the returned string."""
    if not password:
        raise ValueError("password must not be empty")
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    """Constant-time verification. Returns False rather than raising on a mismatch."""
    try:
        _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return True


def needs_rehash(stored_hash: str) -> bool:
    """Whether a stored hash predates the current parameters.

    Argon2's cost parameters should rise with hardware. Checking on each successful
    login is how a deployment migrates without asking anyone to reset a password.
    """
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:  # pragma: no cover - defensive
        return True


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """The verified contents of a token."""

    user_id: str
    token_type: str
    expires_at: datetime
    token_id: str


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    """Seconds until the access token expires, for the client's own scheduling."""


def _encode(
    settings: Settings, user_id: str, token_type: str, lifetime: timedelta
) -> tuple[str, datetime]:
    expires_at = datetime.now(UTC) + lifetime
    payload = {
        "sub": user_id,
        "type": token_type,
        "exp": expires_at,
        "iat": datetime.now(UTC),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm), expires_at


def issue_tokens(settings: Settings, user_id: str) -> TokenPair:
    access_life = timedelta(minutes=settings.access_token_minutes)
    access, expires_at = _encode(settings, user_id, ACCESS, access_life)
    refresh, _ = _encode(settings, user_id, REFRESH, timedelta(days=settings.refresh_token_days))
    return TokenPair(
        access_token=access,
        refresh_token=refresh,
        expires_in=int((expires_at - datetime.now(UTC)).total_seconds()),
    )


def decode_token(settings: Settings, token: str, *, expected: str) -> TokenClaims:
    """Decode and validate, insisting on the token's purpose.

    ``expected`` is not optional on purpose. Accepting any valid signature regardless of
    type is how a refresh token gets used as an access token, quietly extending a
    30-minute credential to a fortnight.
    """
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except jwt.ExpiredSignatureError as error:
        raise TokenError("token has expired") from error
    except jwt.InvalidTokenError as error:
        raise TokenError("token is not valid") from error

    subject = payload.get("sub")
    token_type = payload.get("type")
    if not isinstance(subject, str) or not subject:
        raise TokenError("token has no subject")
    if token_type != expected:
        raise TokenError(f"expected a {expected} token, got {token_type!r}")

    expiry = payload.get("exp")
    token_id = payload.get("jti")
    return TokenClaims(
        user_id=subject,
        token_type=token_type,
        expires_at=datetime.fromtimestamp(float(expiry), tz=UTC) if expiry else datetime.now(UTC),
        token_id=token_id if isinstance(token_id, str) else "",
    )
