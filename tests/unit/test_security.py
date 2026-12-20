from __future__ import annotations

import os

import pytest

from app.core.security import PasswordHasher, validate_new_password

PASSWORD = "a-test-password-only"  # throwaway


@pytest.fixture(scope="module")
def hasher() -> PasswordHasher:
    return PasswordHasher(os.urandom(32))


def test_hash_and_verify(hasher: PasswordHasher) -> None:
    digest = hasher.hash(PASSWORD)
    assert digest.startswith("$argon2id$")
    assert PASSWORD not in digest
    assert hasher.verify(digest, PASSWORD)
    assert not hasher.verify(digest, PASSWORD + "x")
    assert not hasher.needs_rehash(digest)


def test_hashes_are_salted(hasher: PasswordHasher) -> None:
    assert hasher.hash(PASSWORD) != hasher.hash(PASSWORD)


def test_pepper_change_fails(hasher: PasswordHasher) -> None:
    digest = hasher.hash(PASSWORD)
    assert not PasswordHasher(os.urandom(32)).verify(digest, PASSWORD)


def test_garbage_hash_returns_false(hasher: PasswordHasher) -> None:
    assert not hasher.verify("not-a-hash", PASSWORD)


def test_empty_password_rejected(hasher: PasswordHasher) -> None:
    with pytest.raises(ValueError):
        hasher.hash("")


def test_short_pepper_rejected() -> None:
    with pytest.raises(ValueError):
        PasswordHasher(b"short")


def test_dummy_verify_runs(hasher: PasswordHasher) -> None:
    hasher.dummy_verify(PASSWORD)


@pytest.mark.parametrize(
    ("password", "ok"),
    [("short", False), (" leading-space-pw", False), ("long-enough-pw", True), ("x" * 2000, False)],
)
def test_validate_new_password(password: str, ok: bool) -> None:
    assert (validate_new_password(password) is None) is ok
