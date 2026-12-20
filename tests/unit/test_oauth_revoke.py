"""Sign-out: same-origin revocation, retry, and clearing the tokens either way."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from app.services.llm.oauth import errors
from app.services.llm.oauth.service import ChatGptAuth
from tests.fakes.fake_siwc import ISSUED_CLIENT_ID, MemoryStore, SyntheticIssuer, running_issuer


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


def test_disconnect_revokes_refresh_token_and_keeps_registration(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = issuer.stored_record()
    store.put(saved)
    result = auth.disconnect()
    assert result.removed and result.revoked
    assert result.message == errors.REVOKED
    assert issuer.revoked == [
        {
            "token": saved["tokens"]["refresh"],
            "token_type_hint": "refresh_token",
            "client_id": ISSUED_CLIENT_ID,
        }
    ]
    record = store.record()
    assert record is not None and "tokens" not in record
    assert record["client_id"] == ISSUED_CLIENT_ID and record["subject"] == "user-1"
    assert asyncio.run(auth.get_access_token()) is None
    status = auth.status()
    assert status["connected"] is False and status["account_saved"] is True


def test_forget_account_removes_the_row(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    result = auth.disconnect(forget_account=True)
    assert result.revoked
    assert store.record() is None
    assert auth.status()["account_saved"] is False


def test_forget_account_after_sign_out(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    auth.disconnect()
    result = auth.disconnect(forget_account=True)
    assert result.removed and result.message == errors.ACCOUNT_FORGOTTEN
    assert store.record() is None
    assert len(issuer.revoked) == 1


def test_nothing_to_sign_out(auth: ChatGptAuth, issuer: SyntheticIssuer) -> None:
    result = auth.disconnect()
    assert not result.removed and result.message == errors.NOTHING_TO_SIGN_OUT
    assert not issuer.revoked


def test_revocation_retried_once_on_server_error(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    issuer.knobs.revoke_statuses = [503, 200]
    assert auth.disconnect().revoked is True
    assert len(issuer.revoked) == 2


def test_unconfirmed_revocation_still_clears_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    issuer.knobs.revoke_statuses = [503, 503]
    result = auth.disconnect()
    assert result.revoked is False and result.message == errors.NOT_REVOKED
    assert "tokens" not in (store.record() or {})


def test_client_error_is_not_retried(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    issuer.knobs.revoke_statuses = [400]
    assert auth.disconnect().revoked is False
    assert len(issuer.revoked) == 1


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://evil.example/oauth/revoke",
        "http://127.0.0.1:1/oauth/revoke",
        "http://user:pw@127.0.0.1/oauth/revoke",
    ],
)
def test_foreign_revocation_endpoint_is_never_used(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore, endpoint: str
) -> None:
    store.put(issuer.stored_record())
    issuer.knobs.revocation_endpoint = endpoint
    result = auth.disconnect()
    assert result.revoked is False
    assert not issuer.revoked
    assert "tokens" not in (store.record() or {})


def test_openid_configuration_for_another_issuer_is_refused(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    issuer.knobs.openid_issuer = "https://evil.example"
    assert auth.disconnect().revoked is False
    assert not issuer.revoked


def test_revoked_token_is_remembered_as_spent(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = issuer.stored_record()
    store.put(saved)
    auth.disconnect()
    assert saved["tokens"]["refresh"] in auth.vault.spent


def test_unreadable_record_is_removed_on_sign_out(
    auth: ChatGptAuth, store: MemoryStore, issuer: SyntheticIssuer
) -> None:
    store.unreadable = True
    store.text = "garbage"
    result = auth.disconnect()
    assert result.removed and not result.revoked
    assert store.text is None


def test_disconnect_cancels_waiting_sign_in(auth: ChatGptAuth, issuer: SyntheticIssuer) -> None:
    auth.start_sign_in()
    listener = auth.flow._flow.listener  # type: ignore[union-attr]
    auth.disconnect()
    assert auth.status()["login"]["state"] == "idle"
    assert listener is not None and listener.cancelled
