from __future__ import annotations

import os

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.crypto import (
    INFO_SECRETS,
    INFO_SESSIONS,
    CryptoError,
    DerivedKeys,
    SecretBox,
    derive_subkey,
    fingerprint,
)

MASTER = os.urandom(32)
SALT = os.urandom(32)
FAKE_SECRET = "fake-api-key-0123456789abcdef"  # not a real key


@pytest.fixture
def box() -> SecretBox:
    return SecretBox.from_master(MASTER, SALT)


def test_roundtrip(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    assert box.open("openalgo_api_key", token) == FAKE_SECRET


def test_token_format(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    version, kid, body = token.split(":")
    assert version == "v1"
    assert kid == box.kid
    assert FAKE_SECRET not in token
    assert "=" not in body and "+" not in body and "/" not in body  # base64url, unpadded


def test_nonce_is_random(box: SecretBox) -> None:
    assert box.seal("n", FAKE_SECRET) != box.seal("n", FAKE_SECRET)


def test_wrong_master_key_fails(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    other = SecretBox.from_master(os.urandom(32), SALT)
    with pytest.raises(CryptoError):
        other.open("openalgo_api_key", token)


def test_wrong_key_same_kid_fails(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    impostor = SecretBox({box.kid: os.urandom(32)}, box.kid)
    with pytest.raises(CryptoError, match="authentication"):
        impostor.open("openalgo_api_key", token)


def test_wrong_salt_fails(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    with pytest.raises(CryptoError):
        SecretBox.from_master(MASTER, os.urandom(32)).open("openalgo_api_key", token)


def test_tampered_ciphertext_fails(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    prefix, body = token.rsplit(":", 1)
    flipped = body[:-3] + ("A" if body[-3] != "A" else "B") + body[-2:]
    with pytest.raises(CryptoError):
        box.open("openalgo_api_key", f"{prefix}:{flipped}")


@pytest.mark.parametrize(
    "token",
    ["", "v1", "v1:kid", "v2:k:abcd", "v1:k:!!!!", "v1:unknown:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"],
)
def test_malformed_tokens_fail(box: SecretBox, token: str) -> None:
    with pytest.raises(CryptoError):
        box.open("openalgo_api_key", token)


def test_truncated_token_fails(box: SecretBox) -> None:
    token = box.seal("n", FAKE_SECRET)
    prefix, body = token.rsplit(":", 1)
    with pytest.raises(CryptoError):
        box.open("n", f"{prefix}:{body[:20]}")


def test_wrong_aad_name_fails(box: SecretBox) -> None:
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    with pytest.raises(CryptoError):
        box.open("oauth:chatgpt", token)


def test_subkeys_are_distinct() -> None:
    keys = DerivedKeys.from_master(MASTER, SALT)
    secrets_key = derive_subkey(MASTER, SALT, INFO_SECRETS)
    assert keys.session_key == derive_subkey(MASTER, SALT, INFO_SESSIONS)
    assert keys.session_key != secrets_key
    assert MASTER not in (keys.session_key, secrets_key)


def test_short_master_key_rejected() -> None:
    with pytest.raises(ValueError):
        derive_subkey(b"short", SALT, INFO_SECRETS)


def test_fingerprint_shape() -> None:
    fp = fingerprint(FAKE_SECRET)
    assert fp.startswith("...cdef #")
    assert len(fp.split("#")[1]) == 8


def test_fingerprint_short_secret_hides_tail() -> None:
    assert fingerprint("abc12345").startswith("#")


@settings(max_examples=200, deadline=None)
@given(st.text(min_size=1, max_size=200))
def test_fingerprint_never_contains_secret(secret: str) -> None:
    fp = fingerprint(secret)
    # The fingerprint shows at most four trailing characters, and only for
    # secrets long enough that four characters are a small fraction.
    if len(secret) >= 5:
        assert secret not in fp
    if len(secret) < 12:
        assert secret[-4:] not in fp.split("#")[0]


@settings(max_examples=50, deadline=None)
@given(name=st.from_regex(r"[a-z0-9_:.-]{1,64}", fullmatch=True), secret=st.text(max_size=300))
def test_roundtrip_property(name: str, secret: str) -> None:
    box = SecretBox.from_master(MASTER, SALT)
    assert box.open(name, box.seal(name, secret)) == secret


# Context binding (v2 tokens).

HOST_A = "http://127.0.0.1:5000"
HOST_B = "http://collector.example"


def test_bound_token_opens_only_for_its_context() -> None:
    box = SecretBox.from_master(MASTER, SALT)
    token = box.seal("openalgo_api_key", FAKE_SECRET, HOST_A)
    assert token.startswith("v2:")
    assert box.open("openalgo_api_key", token, HOST_A) == FAKE_SECRET
    with pytest.raises(CryptoError):
        box.open("openalgo_api_key", token, HOST_B)
    with pytest.raises(CryptoError):
        box.open("openalgo_api_key", token)  # no context given


def test_bound_token_cannot_be_relabelled_as_v1() -> None:
    box = SecretBox.from_master(MASTER, SALT)
    token = box.seal("openalgo_api_key", FAKE_SECRET, HOST_A)
    downgraded = "v1:" + token.split(":", 1)[1]
    with pytest.raises(CryptoError):
        box.open("openalgo_api_key", downgraded, HOST_B)


def test_unbound_v1_token_still_opens() -> None:
    box = SecretBox.from_master(MASTER, SALT)
    token = box.seal("openalgo_api_key", FAKE_SECRET)
    assert token.startswith("v1:")
    assert box.open("openalgo_api_key", token, HOST_A) == FAKE_SECRET
