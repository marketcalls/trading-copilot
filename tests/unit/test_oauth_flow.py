"""The sign-in flow end to end against the synthetic issuer."""

from __future__ import annotations

import time
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

from app.services.llm.oauth import constants, errors, flow
from app.services.llm.oauth.service import ChatGptAuth, client_fingerprint, mask_email
from tests.fakes.fake_siwc import (
    ALL_SCOPES,
    HOST_ID,
    ISSUED_CLIENT_ID,
    MemoryStore,
    SyntheticIssuer,
    browser_get,
    running_issuer,
)


@pytest.fixture
def issuer(monkeypatch: pytest.MonkeyPatch) -> Iterator[SyntheticIssuer]:
    with running_issuer(monkeypatch) as instance:
        yield instance


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def auth(issuer: SyntheticIssuer, store: MemoryStore) -> Iterator[ChatGptAuth]:
    service = ChatGptAuth(store, preferred_port=0)
    yield service
    service.close()


def query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def wait_state(auth: ChatGptAuth, *, leave: str = flow.WAITING, seconds: float = 10.0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = auth.flow.status().state
        if state != leave:
            return state
        time.sleep(0.02)
    raise AssertionError(f"still {leave}")


def sign_in(auth: ChatGptAuth, issuer: SyntheticIssuer, **approve: object) -> tuple[str, str]:
    url = auth.start_sign_in()
    callback = issuer.approve(url, **approve)  # type: ignore[arg-type]
    status, _page = browser_get(callback)
    assert status == 200
    return wait_state(auth), auth.flow.status().message


def test_first_sign_in_registers_and_stores_record(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    url = auth.start_sign_in()
    params = query(url)
    assert url.startswith(f"{issuer.origin}/api/accounts/authorize?")
    assert params["client_id"] == [constants.DYNAMIC_CLIENT_ID]
    assert params["agent_name_hint"] == ["trading-copilot"]
    assert params["ext_agent_host_id"] == [HOST_ID]
    assert params["response_type"] == ["code"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == [" ".join(constants.SCOPES)]
    assert params["resource"] == [f"{issuer.origin}/v1"]
    redirect = urlsplit(params["redirect_uri"][0])
    assert redirect.scheme == "http" and redirect.hostname == "127.0.0.1"
    assert redirect.path == "/auth/callback"
    assert "login_hint" not in params and "prompt" not in params
    assert auth.status()["login"]["state"] == "waiting"

    status, _page = browser_get(issuer.approve(url))
    assert status == 200
    assert wait_state(auth) == flow.AUTHORIZED

    record = store.record()
    assert record is not None
    assert record["client_id"] == ISSUED_CLIENT_ID
    assert record["subject"] == "user-1"
    assert record["host_id"] == HOST_ID
    assert record["email"] == "trader@example.com"
    assert record["tokens"]["scopes"] == ALL_SCOPES
    assert record["tokens"]["refresh"].startswith("rt_")
    exchange = issuer.token_posts("authorization_code")[0]
    assert exchange["client_id"] == ISSUED_CLIENT_ID
    assert exchange["redirect_uri"] == params["redirect_uri"][0]
    assert exchange["resource"] == f"{issuer.origin}/v1"
    assert len(exchange["code_verifier"]) >= 43


def test_status_after_sign_in_never_leaks_secrets(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    sign_in(auth, issuer)
    status = auth.status()
    assert status["connected"] is True and status["plan_usage_allowed"] is True
    assert status["email"] == "t***r@example.com"
    assert status["fingerprint"] == client_fingerprint(ISSUED_CLIENT_ID)
    text = repr(status)
    record = store.record()
    assert record is not None
    for secret in (
        record["tokens"]["access"],
        record["tokens"]["refresh"],
        record["tokens"]["id"],
        record["subject"],
        record["email"],
        ISSUED_CLIENT_ID,
    ):
        assert secret not in text


def test_reauthorization_reuses_client_id_with_login_hint(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    url = auth.start_sign_in()
    params = query(url)
    assert params["client_id"] == [ISSUED_CLIENT_ID]
    assert params["login_hint"] == ["trader@example.com"]
    assert "agent_name_hint" not in params
    auth.cancel()


def test_prompt_consent_when_saved_tokens_lack_the_direct_scope(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record(scopes=["openid", "email"]))
    assert query(auth.start_sign_in())["prompt"] == ["consent"]
    auth.cancel()


def test_denied_sign_in_fails_and_stores_nothing(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    state, message = sign_in(auth, issuer, deny=True)
    assert state == flow.FAILED and message == errors.NOT_APPROVED
    assert store.record() is None


def test_callback_without_issued_client_id_fails(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    state, message = sign_in(auth, issuer, callback_client_id=None)
    assert state == flow.FAILED and message == errors.REGISTRATION_INCOMPLETE
    assert store.record() is None


def test_callback_with_placeholder_client_id_fails(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    state, message = sign_in(auth, issuer, callback_client_id=constants.DYNAMIC_CLIENT_ID)
    assert state == flow.FAILED and message == errors.REGISTRATION_INCOMPLETE
    assert store.record() is None


def test_callback_client_id_must_match_saved_one(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    state, message = sign_in(auth, issuer, callback_client_id="app_other_registration")
    assert state == flow.FAILED and message == errors.REGISTRATION_MISMATCH
    assert not issuer.token_posts("authorization_code")


def test_issued_client_id_is_reused_after_failed_exchange(
    auth: ChatGptAuth, issuer: SyntheticIssuer
) -> None:
    issuer.knobs.exchange_status = 500
    state, message = sign_in(auth, issuer)
    assert state == flow.FAILED and message == errors.EXCHANGE_FAILED
    issuer.knobs.exchange_status = None
    url = auth.start_sign_in()
    assert query(url)["client_id"] == [ISSUED_CLIENT_ID]
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.AUTHORIZED


def test_different_account_is_refused_on_re_sign_in(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = issuer.stored_record()
    store.put(saved)
    state, message = sign_in(auth, issuer, subject="user-2")
    assert state == flow.FAILED and message == errors.DIFFERENT_ACCOUNT
    assert store.record() == saved


def test_sign_in_without_direct_scope_is_not_authorized(
    auth: ChatGptAuth, issuer: SyntheticIssuer
) -> None:
    state, message = sign_in(auth, issuer, scopes=["openid", "profile", "email"])
    assert state == flow.FAILED and message == errors.CONSENT
    assert auth.status()["connected"] is False


def test_direct_scope_without_refresh_token_is_refused(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    issuer.knobs.exchange_omit_refresh = True
    state, message = sign_in(auth, issuer)
    assert state == flow.FAILED and message == errors.INCOMPLETE
    assert store.record() is None


@pytest.mark.parametrize(
    ("knob", "value"),
    [
        ("exchange_token_type", "mac"),
        ("exchange_expires_in", 0),
        ("exchange_expires_in", 90_000),
    ],
)
def test_invalid_token_reply_is_refused(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore, knob: str, value: object
) -> None:
    setattr(issuer.knobs, knob, value)
    state, message = sign_in(auth, issuer)
    assert state == flow.FAILED and message == errors.INCOMPLETE
    assert store.record() is None


@pytest.mark.parametrize(
    ("knob", "value"),
    [
        ("exchange_nonce", "replayed-nonce"),
        ("exchange_audience", "app_someone_else"),
        ("exchange_key", "rogue"),
    ],
)
def test_unverifiable_id_token_is_refused(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore, knob: str, value: str
) -> None:
    setattr(issuer.knobs, knob, value)
    state, message = sign_in(auth, issuer)
    assert state == flow.FAILED and message == errors.UNVERIFIED
    assert store.record() is None


def test_jwks_outage_fails_before_spending_the_code(
    auth: ChatGptAuth, issuer: SyntheticIssuer
) -> None:
    issuer.knobs.jwks_status = 503
    state, message = sign_in(auth, issuer)
    assert state == flow.FAILED and message == errors.KEYS_UNAVAILABLE
    assert not issuer.token_posts("authorization_code")


def test_cancel_stops_waiting_sign_in(auth: ChatGptAuth, issuer: SyntheticIssuer) -> None:
    url = auth.start_sign_in()
    assert auth.cancel() is True
    assert auth.status()["login"]["state"] == "cancelled"
    assert auth.status()["login"]["message"] == errors.CANCELLED
    callback = issuer.approve(url)
    with pytest.raises(OSError):
        browser_get(callback, timeout=1)
    assert auth.cancel() is False


def test_new_start_replaces_waiting_sign_in(auth: ChatGptAuth, issuer: SyntheticIssuer) -> None:
    first = auth.start_sign_in()
    second = auth.start_sign_in()
    assert query(first)["state"] != query(second)["state"]
    browser_get(issuer.approve(second))
    assert wait_state(auth) == flow.AUTHORIZED


def test_sign_in_expires(issuer: SyntheticIssuer, store: MemoryStore) -> None:
    service = ChatGptAuth(store, preferred_port=0, lifetime=0.5)
    try:
        service.start_sign_in()
        assert wait_state(service) == flow.EXPIRED
        assert service.status()["login"]["message"] == errors.EXPIRED
    finally:
        service.close()


def test_saved_record_changed_during_sign_in_is_not_overwritten(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    url = auth.start_sign_in()
    other = issuer.stored_record(client_id="app_other", subject="user-9")
    store.put(other)
    auth.vault.forget_cache()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.CHANGED_DURING
    assert store.record() == other


def test_listener_failure_is_reported(auth: ChatGptAuth, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm.oauth import listener

    def refuse(_port: int = 0) -> None:
        raise errors.OAuthError(errors.LISTENER_FAILED)

    monkeypatch.setattr(listener, "bind", refuse)
    with pytest.raises(errors.OAuthError):
        auth.start_sign_in()
    assert auth.status()["login"]["state"] == "failed"


def test_mask_email() -> None:
    assert mask_email("trader@example.com") == "t***r@example.com"
    assert mask_email("ab@example.com") == "a***@example.com"
    assert mask_email(None) is None
    assert mask_email("no-at-sign") is None
