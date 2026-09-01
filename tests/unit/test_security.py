"""Password hashing and token issuing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from tengine.api.config import Settings
from tengine.api.security import (
    ACCESS,
    REFRESH,
    TokenError,
    decode_token,
    hash_password,
    issue_tokens,
    verify_password,
)

KEY = "a-test-signing-key-that-is-comfortably-long-enough"


@pytest.fixture
def settings() -> Settings:
    return Settings(secret_key=KEY)


class TestPasswordHashing:
    def test_a_password_verifies_against_its_hash(self) -> None:
        stored = hash_password("correct horse battery staple")
        assert verify_password(stored, "correct horse battery staple")

    def test_a_wrong_password_does_not(self) -> None:
        stored = hash_password("correct horse battery staple")
        assert not verify_password(stored, "Correct horse battery staple")

    def test_the_hash_is_salted(self) -> None:
        """Identical passwords must not produce identical hashes, or a leaked table
        immediately reveals which users share a password."""
        assert hash_password("same") != hash_password("same")

    def test_the_plaintext_is_not_in_the_hash(self) -> None:
        assert "hunter2" not in hash_password("hunter2")

    def test_it_is_argon2id(self) -> None:
        assert hash_password("x").startswith("$argon2id$")

    def test_a_malformed_hash_returns_false_rather_than_raising(self) -> None:
        """A corrupt stored hash is a failed login, not a 500."""
        assert not verify_password("not-a-hash", "anything")

    def test_an_empty_password_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            hash_password("")


class TestTokens:
    def test_an_access_token_round_trips(self, settings: Settings) -> None:
        pair = issue_tokens(settings, "user-1")
        claims = decode_token(settings, pair.access_token, expected=ACCESS)
        assert claims.user_id == "user-1"
        assert claims.token_type == ACCESS

    def test_a_refresh_token_round_trips(self, settings: Settings) -> None:
        pair = issue_tokens(settings, "user-1")
        assert decode_token(settings, pair.refresh_token, expected=REFRESH).user_id == "user-1"

    def test_an_access_token_is_not_accepted_as_a_refresh_token(self, settings: Settings) -> None:
        """The check that stops a 30-minute credential becoming a fortnight-long one."""
        pair = issue_tokens(settings, "user-1")
        with pytest.raises(TokenError, match="expected a refresh token"):
            decode_token(settings, pair.access_token, expected=REFRESH)

    def test_a_refresh_token_is_not_accepted_as_an_access_token(self, settings: Settings) -> None:
        pair = issue_tokens(settings, "user-1")
        with pytest.raises(TokenError, match="expected a access token"):
            decode_token(settings, pair.refresh_token, expected=ACCESS)

    def test_a_token_signed_with_another_key_is_refused(self, settings: Settings) -> None:
        other = Settings(secret_key="a-completely-different-key-also-long-enough!")
        forged = issue_tokens(other, "user-1").access_token
        with pytest.raises(TokenError, match="not valid"):
            decode_token(settings, forged, expected=ACCESS)

    def test_an_expired_token_is_refused(self, settings: Settings) -> None:
        stale = jwt.encode(
            {
                "sub": "user-1",
                "type": ACCESS,
                "exp": datetime.now(UTC) - timedelta(minutes=1),
            },
            settings.secret_key,
            algorithm=settings.algorithm,
        )
        with pytest.raises(TokenError, match="expired"):
            decode_token(settings, stale, expected=ACCESS)

    def test_an_unsigned_token_is_refused(self, settings: Settings) -> None:
        """The `alg: none` attack, which is why the algorithm list is explicit."""
        unsigned = jwt.encode({"sub": "user-1", "type": ACCESS}, key="", algorithm="none")
        with pytest.raises(TokenError):
            decode_token(settings, unsigned, expected=ACCESS)

    def test_a_token_without_a_subject_is_refused(self, settings: Settings) -> None:
        anonymous = jwt.encode(
            {"type": ACCESS, "exp": datetime.now(UTC) + timedelta(minutes=5)},
            settings.secret_key,
            algorithm=settings.algorithm,
        )
        with pytest.raises(TokenError, match="no subject"):
            decode_token(settings, anonymous, expected=ACCESS)

    def test_garbage_is_refused(self, settings: Settings) -> None:
        with pytest.raises(TokenError):
            decode_token(settings, "not.a.token", expected=ACCESS)

    def test_each_pair_is_unique(self, settings: Settings) -> None:
        """A jti per token, so one can be revoked without revoking every token."""
        first = issue_tokens(settings, "user-1")
        second = issue_tokens(settings, "user-1")
        assert first.access_token != second.access_token

    def test_the_access_token_expires_before_the_refresh_token(self, settings: Settings) -> None:
        pair = issue_tokens(settings, "user-1")
        access = decode_token(settings, pair.access_token, expected=ACCESS)
        refresh = decode_token(settings, pair.refresh_token, expected=REFRESH)
        assert access.expires_at < refresh.expires_at


class TestSettingsValidation:
    def test_a_short_signing_key_is_refused(self) -> None:
        """RFC 7518 §3.2. PyJWT only warns, and a warning in a startup log is missable."""
        with pytest.raises(ValueError, match="at least 32 bytes"):
            Settings(secret_key="too-short")

    def test_a_generated_key_is_long_enough(self) -> None:
        assert len(Settings().secret_key.encode()) >= 32

    def test_nonsense_lifetimes_are_refused(self) -> None:
        with pytest.raises(ValueError, match="at least one unit"):
            Settings(secret_key=KEY, access_token_minutes=0)
