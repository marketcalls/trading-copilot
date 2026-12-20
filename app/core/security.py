"""Password hashing: argon2id over HMAC-SHA256(pepper, password).

The pepper lives in .env, not in the database, so a leaked copilot.db alone
is not enough to run an offline guessing attack. Pre-hashing with HMAC also
gives argon2 a fixed 32-byte input regardless of password length.
"""

from __future__ import annotations

import hashlib
import hmac

from argon2 import PasswordHasher as _Argon2Hasher
from argon2 import Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 1024


class PasswordHasher:
    """argon2id hasher with an HMAC pepper."""

    def __init__(self, pepper: bytes) -> None:
        if len(pepper) < 16:
            raise ValueError("pepper must be at least 16 bytes")
        self._pepper = pepper
        # RFC 9106 second recommended option (64 MiB, t=3, p=4) is the
        # argon2-cffi default profile; stated explicitly so it is reviewable.
        self._argon = _Argon2Hasher(
            time_cost=3, memory_cost=64 * 1024, parallelism=4, hash_len=32, type=Type.ID
        )
        self._dummy_hash: str | None = None

    def _prehash(self, password: str) -> bytes:
        return hmac.new(self._pepper, password.encode("utf-8"), hashlib.sha256).digest()

    def hash(self, password: str) -> str:
        if not password:
            raise ValueError("password must not be empty")
        return self._argon.hash(self._prehash(password))

    def verify(self, password_hash: str, password: str) -> bool:
        """Return True if ``password`` matches. Never raises on a mismatch."""
        try:
            return self._argon.verify(password_hash, self._prehash(password))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        return self._argon.check_needs_rehash(password_hash)

    def dummy_verify(self, password: str) -> None:
        """Spend the same time as a real verify, for unknown usernames.

        Without this, a login for a non-existent user returns measurably
        faster and leaks which usernames exist.
        """
        if self._dummy_hash is None:
            self._dummy_hash = self.hash("dummy-password-for-timing")
        self.verify(self._dummy_hash, password)


def validate_new_password(password: str) -> str | None:
    """Return an error message for a weak new password, or None if acceptable."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    if password.strip() != password:
        return "Password must not start or end with whitespace."
    return None
