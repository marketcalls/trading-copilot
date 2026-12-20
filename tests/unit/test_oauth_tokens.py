"""ID token verification failures and token endpoint reply validation."""

from __future__ import annotations

import time
from collections.abc import Iterator

import jwt
import pytest

from app.services.llm.oauth import errors
from app.services.llm.oauth.record import Tokens
from app.services.llm.oauth.tokens import parse_token_set, verify_id_token
from tests.fakes.fake_siwc import ALL_SCOPES, ISSUED_CLIENT_ID, SyntheticIssuer, running_issuer

NONCE = "n" * 43


@pytest.fixture
def issuer(monkeypatch: pytest.MonkeyPatch) -> Iterator[SyntheticIssuer]:
    with running_issuer(monkeypatch) as instance:
        yield instance


@pytest.fixture
def keys(issuer: SyntheticIssuer) -> jwt.PyJWKSet:
    return jwt.PyJWKSet.from_dict(issuer.jwks())


def token(fake: SyntheticIssuer, /, **overrides: object) -> str:
    values: dict[str, object] = {
        "client_id": ISSUED_CLIENT_ID,
        "subject": "user-1",
        "nonce": NONCE,
        "email": "trader@example.com",
    }
    values.update(overrides)
    return fake.id_token(**values)  # type: ignore[arg-type]


def test_valid_rs256_token(issuer: SyntheticIssuer, keys: jwt.PyJWKSet) -> None:
    identity = verify_id_token(keys, token(issuer), ISSUED_CLIENT_ID, nonce=NONCE)
    assert identity.subject == "user-1"
    assert identity.email == "trader@example.com"
    assert "user-1" not in repr(identity) and "trader" not in repr(identity)


def test_valid_es256_token(issuer: SyntheticIssuer, keys: jwt.PyJWKSet) -> None:
    identity = verify_id_token(keys, token(issuer, key="ec"), ISSUED_CLIENT_ID, nonce=NONCE)
    assert identity.subject == "user-1"


def test_nonce_not_checked_for_refresh(issuer: SyntheticIssuer, keys: jwt.PyJWKSet) -> None:
    assert verify_id_token(keys, token(issuer, nonce=None), ISSUED_CLIENT_ID, nonce=None)


@pytest.mark.parametrize(
    ("overrides", "client_id", "nonce"),
    [
        ({"key": "rogue"}, ISSUED_CLIENT_ID, NONCE),  # signed by an unknown key
        ({"key": "hs256"}, ISSUED_CLIENT_ID, NONCE),  # HMAC confusion
        ({"key": "none"}, ISSUED_CLIENT_ID, NONCE),  # unsigned
        ({"key": "ec-as-rsa"}, ISSUED_CLIENT_ID, NONCE),  # header alg disagrees with key
        ({"issuer": "https://evil.example"}, ISSUED_CLIENT_ID, NONCE),
        ({}, "app_someone_else", NONCE),  # audience is another client
        ({"client_id": "app_someone_else"}, ISSUED_CLIENT_ID, NONCE),
        ({"nonce": "other"}, ISSUED_CLIENT_ID, NONCE),
        ({"nonce": None}, ISSUED_CLIENT_ID, NONCE),  # nonce missing
        ({"lifetime": -120}, ISSUED_CLIENT_ID, NONCE),  # expired beyond the leeway
        ({"issued_ago": -600, "lifetime": 3600}, ISSUED_CLIENT_ID, NONCE),  # issued in the future
        ({"omit": ("sub",)}, ISSUED_CLIENT_ID, NONCE),
        ({"omit": ("iat",)}, ISSUED_CLIENT_ID, NONCE),
        ({"omit": ("exp",)}, ISSUED_CLIENT_ID, NONCE),
        ({"omit": ("iss",)}, ISSUED_CLIENT_ID, NONCE),
        ({"extra": {"sub": ""}}, ISSUED_CLIENT_ID, NONCE),
        ({"extra": {"aud": [ISSUED_CLIENT_ID, "other"]}}, ISSUED_CLIENT_ID, NONCE),
    ],
)
def test_verification_failures(
    issuer: SyntheticIssuer,
    keys: jwt.PyJWKSet,
    overrides: dict[str, object],
    client_id: str,
    nonce: str,
) -> None:
    with pytest.raises(errors.OAuthError) as caught:
        verify_id_token(keys, token(issuer, **overrides), client_id, nonce=nonce)
    assert str(caught.value) == errors.UNVERIFIED


def test_multiple_audiences_accepted_with_matching_azp(
    issuer: SyntheticIssuer, keys: jwt.PyJWKSet
) -> None:
    value = token(issuer, extra={"aud": [ISSUED_CLIENT_ID, "other"], "azp": ISSUED_CLIENT_ID})
    assert verify_id_token(keys, value, ISSUED_CLIENT_ID, nonce=NONCE).subject == "user-1"


def test_leeway_of_thirty_seconds(issuer: SyntheticIssuer, keys: jwt.PyJWKSet) -> None:
    within = token(issuer, issued_ago=3610, lifetime=3600)  # expired 10 s ago
    assert verify_id_token(keys, within, ISSUED_CLIENT_ID, nonce=NONCE)
    beyond = token(issuer, issued_ago=3700, lifetime=3600)  # expired 100 s ago
    with pytest.raises(errors.OAuthError):
        verify_id_token(keys, beyond, ISSUED_CLIENT_ID, nonce=NONCE)


def test_garbage_token_and_unknown_kid(issuer: SyntheticIssuer, keys: jwt.PyJWKSet) -> None:
    for value in ("not-a-jwt", "a.b.c", ""):
        with pytest.raises(errors.OAuthError):
            verify_id_token(keys, value, ISSUED_CLIENT_ID, nonce=None)
    other = jwt.encode({"sub": "x"}, issuer.rsa_key, algorithm="RS256", headers={"kid": "nope"})
    with pytest.raises(errors.OAuthError):
        verify_id_token(keys, other, ISSUED_CLIENT_ID, nonce=None)


def test_failure_log_never_contains_the_token(
    issuer: SyntheticIssuer, keys: jwt.PyJWKSet, caplog: pytest.LogCaptureFixture
) -> None:
    value = token(issuer, nonce="other")
    with pytest.raises(errors.OAuthError):
        verify_id_token(keys, value, ISSUED_CLIENT_ID, nonce=NONCE)
    assert value not in caplog.text
    assert "nonce mismatch" in caplog.text


# Token set validation.


def reply(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "access_token": "at_" + "a" * 20,
        "refresh_token": "rt_" + "r" * 20,
        "id_token": "header.payload.signature",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": " ".join(ALL_SCOPES),
    }
    for name, value in overrides.items():
        if value is ...:
            body.pop(name, None)
        else:
            body[name] = value
    return body


def test_valid_token_set() -> None:
    now = 1_000_000.0
    tokens = parse_token_set(reply(earliest_refresh_at=now + 5), require_id=True, now=now)
    assert tokens.expires_at == now + 3600
    assert tokens.plan_allowed and tokens.refresh.startswith("rt_")
    assert tokens.earliest_refresh_at == now + 5
    assert "at_" not in repr(tokens) and "rt_" not in repr(tokens)


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_type": "mac"},
        {"token_type": ...},
        {"token_type": 1},
        {"expires_in": 0},
        {"expires_in": -1},
        {"expires_in": 86_401},
        {"expires_in": "3600"},
        {"expires_in": True},
        {"expires_in": float("inf")},
        {"expires_in": ...},
        {"access_token": ""},
        {"access_token": ...},
        {"refresh_token": ...},  # the direct scope needs a refresh token
        {"refresh_token": ""},
        {"id_token": ...},  # required on the exchange
        {"scope": 5},
    ],
)
def test_invalid_token_sets(overrides: dict[str, object]) -> None:
    with pytest.raises(errors.OAuthError) as caught:
        parse_token_set(reply(**overrides), require_id=True)
    assert str(caught.value) == errors.INCOMPLETE


def test_expires_in_upper_bound_is_inclusive() -> None:
    assert parse_token_set(reply(expires_in=86_400), require_id=True, now=0).expires_at == 86_400


def test_bearer_is_case_insensitive() -> None:
    assert parse_token_set(reply(token_type="bearer"), require_id=True)


def test_refresh_token_optional_without_direct_scope() -> None:
    tokens = parse_token_set(reply(refresh_token=..., scope="openid email"), require_id=True)
    assert tokens.refresh == "" and not tokens.plan_allowed


def test_scopes_fall_back_to_callback_then_previous() -> None:
    from_callback = parse_token_set(
        reply(scope=...), require_id=True, fallback_scopes=tuple(ALL_SCOPES)
    )
    assert from_callback.plan_allowed
    previous = Tokens(
        access="a", refresh="r", id_token="i", scopes=tuple(ALL_SCOPES), expires_at=time.time()
    )
    renewed = parse_token_set(reply(scope=..., id_token=...), previous=previous)
    assert renewed.scopes == tuple(ALL_SCOPES)
    assert renewed.id_token == "i"
    with pytest.raises(errors.OAuthError):
        parse_token_set(reply(scope=...), require_id=True)
