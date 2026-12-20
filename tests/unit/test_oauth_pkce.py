"""PKCE S256, state and nonce generation, and the test-only endpoint override."""

from __future__ import annotations

import base64
import hashlib

import pytest

from app.services.llm.oauth import constants, pkce


def test_challenge_matches_rfc7636_appendix_b() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce.challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_challenge_is_unpadded_base64url_sha256() -> None:
    verifier = pkce.new_verifier()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode()
    assert pkce.challenge(verifier) == expected.rstrip("=")
    assert "=" not in pkce.challenge(verifier)


def test_verifier_is_within_rfc_length_and_alphabet() -> None:
    for _ in range(20):
        verifier = pkce.new_verifier()
        assert 43 <= len(verifier) <= 128
        assert all(ch.isalnum() or ch in "-._~" for ch in verifier)


@pytest.mark.parametrize("bad", ["short", "x" * 129, "a" * 42, "a" * 50 + " ", "a" * 50 + "+"])
def test_challenge_refuses_malformed_verifiers(bad: str) -> None:
    with pytest.raises(ValueError):
        pkce.challenge(bad)


def test_state_nonce_and_verifier_are_unique() -> None:
    pairs = [pkce.PkcePair.generate() for _ in range(50)]
    assert len({p.state for p in pairs}) == 50
    assert len({p.nonce for p in pairs}) == 50
    assert len({p.verifier for p in pairs}) == 50
    assert all(len(p.state) >= 40 and len(p.nonce) >= 40 for p in pairs)


def test_pair_repr_hides_its_secrets() -> None:
    pair = pkce.PkcePair.generate()
    text = repr(pair)
    for secret in (pair.state, pair.nonce, pair.verifier):
        assert secret not in text


# Endpoint override: honoured only with COPILOT_ENV=test and only on 127.0.0.1.


def test_production_endpoints_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(constants.ENV_MODE, raising=False)
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, "http://127.0.0.1:9999")
    assert constants.issuer() == "https://auth.openai.com"
    assert constants.resource() == "https://api.openai.com/v1"
    assert constants.token_endpoint() == "https://auth.openai.com/api/accounts/oauth/token"
    assert constants.authorize_endpoint() == "https://auth.openai.com/api/accounts/authorize"
    assert constants.is_test_issuer() is False


def test_override_needs_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(constants.ENV_MODE, "production")
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, "http://127.0.0.1:9999")
    assert constants.issuer() == constants.PRODUCTION_ISSUER


def test_override_in_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(constants.ENV_MODE, "test")
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, "http://127.0.0.1:9999/")
    assert constants.issuer() == "http://127.0.0.1:9999"
    assert constants.resource() == "http://127.0.0.1:9999/v1"
    assert constants.is_test_issuer() is True


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "http://localhost:9999",
        "http://10.0.0.5:9999",
        "http://127.0.0.1",
        "http://user:pw@127.0.0.1:9999",
        "http://127.0.0.1:9999/path",
        "http://127.0.0.1:9999?x=1",
        "https://127.0.0.1:9999",
    ],
)
def test_override_refuses_anything_but_loopback_http_origin(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.setenv(constants.ENV_MODE, "test")
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, origin)
    with pytest.raises(ValueError):
        constants.issuer()


def test_own_registration_constants() -> None:
    assert constants.AGENT_NAME_HINT == "trading-copilot"
    assert constants.SECRET_NAME == "oauth:chatgpt_plan"
    assert constants.DIRECT_SCOPE in constants.SCOPES
    assert constants.CALLBACK_HOST == "127.0.0.1"
    assert constants.CALLBACK_PATH == "/auth/callback"
