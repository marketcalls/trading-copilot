"""Lazy single-flight refresh, spent-token protection and terminal errors."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from typing import Any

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


def expiring(issuer: SyntheticIssuer, **kwargs: Any) -> dict[str, Any]:
    """A saved record whose access token has less than the 60 s margin left."""
    return issuer.stored_record(expires_in=kwargs.pop("expires_in", 30), **kwargs)


def test_fresh_token_returned_without_network(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = issuer.stored_record(expires_in=3600)
    store.put(saved)
    assert asyncio.run(auth.get_access_token()) == saved["tokens"]["access"]
    # Second call is served from memory: no new database read either.
    reads = store.reads
    assert asyncio.run(auth.get_access_token()) == saved["tokens"]["access"]
    assert store.reads == reads
    assert not issuer.token_posts("refresh_token")


def test_no_sign_in_returns_none_and_require_raises(auth: ChatGptAuth) -> None:
    assert asyncio.run(auth.get_access_token()) is None
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.SIGN_IN


def test_unreadable_record_says_so(auth: ChatGptAuth, store: MemoryStore) -> None:
    store.unreadable = True
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.UNREADABLE


def test_missing_direct_scope_asks_for_consent(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record(scopes=["openid", "email"]))
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.CONSENT


def test_refresh_rotates_and_saves(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    access = asyncio.run(auth.require_access_token())
    assert access != saved["tokens"]["access"]
    posts = issuer.token_posts("refresh_token")
    assert len(posts) == 1
    assert posts[0]["refresh_token"] == saved["tokens"]["refresh"]
    assert posts[0]["client_id"] == ISSUED_CLIENT_ID
    assert posts[0]["resource"] == f"{issuer.origin}/v1"
    record = store.record()
    assert record is not None
    assert record["tokens"]["access"] == access
    assert record["tokens"]["refresh"] != saved["tokens"]["refresh"]
    assert record["tokens"]["expires_at"] > time.time() + 3000


def test_single_flight_under_asyncio_concurrency(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_delay = 0.3

    async def many() -> list[str]:
        return await asyncio.gather(*(auth.require_access_token() for _ in range(25)))

    tokens = asyncio.run(many())
    assert len(set(tokens)) == 1
    assert len(issuer.token_posts("refresh_token")) == 1


def test_single_flight_across_threads_and_event_loops(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_delay = 0.3
    barrier = threading.Barrier(12)
    results: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        if index % 2:
            token = asyncio.run(auth.require_access_token())
        else:
            token = auth.require_access_token_sync()
        with lock:
            results.append(token)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(results) == 12 and len(set(results)) == 1
    assert len(issuer.token_posts("refresh_token")) == 1


def test_cancelled_waiter_does_not_lose_the_renewal(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.refresh_delay = 0.4

    async def impatient() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(auth.require_access_token(), 0.05)

    asyncio.run(impatient())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        record = store.record()
        if record and record["tokens"]["refresh"] != saved["tokens"]["refresh"]:
            break
        time.sleep(0.05)
    issuer.knobs.refresh_delay = 0
    token = asyncio.run(auth.require_access_token())
    assert token == store.record()["tokens"]["access"]  # type: ignore[index]
    assert len(issuer.token_posts("refresh_token")) == 1


def test_row_is_reread_before_spending_refresh_token(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    asyncio.run(auth.get_access_token())  # renews and caches
    first_refresh_count = len(issuer.token_posts("refresh_token"))
    # Another process renewed since: the row now holds a fresh, different sign-in.
    other = issuer.stored_record(expires_in=3600)
    store.put(other)
    # Force our cached copy to look expired so a refresh is attempted.
    cached = auth.vault.cached()
    assert cached is not None and cached.record is not None and cached.record.tokens is not None
    from dataclasses import replace

    stale = cached.record.with_tokens(replace(cached.record.tokens, expires_at=time.time()))
    auth.vault.publish(stale)
    token = asyncio.run(auth.require_access_token())
    assert token == other["tokens"]["access"]
    assert len(issuer.token_posts("refresh_token")) == first_refresh_count


def test_spent_refresh_token_in_row_is_never_presented_again(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    store.write_ok = False  # the renewed record cannot be saved
    token = asyncio.run(auth.require_access_token())
    assert store.record() == saved  # the row still holds the spent token
    store.write_ok = True
    # The in-memory successor is used; the spent token in the row is not presented.
    assert asyncio.run(auth.require_access_token()) == token
    presented = issuer.refresh_presented
    assert presented.count(saved["tokens"]["refresh"]) == 1


@pytest.mark.parametrize(
    "code",
    [
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    ],
)
def test_terminal_errors_clear_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore, code: str
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_status = 400
    issuer.knobs.refresh_error = code
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.SIGN_IN_AGAIN
    record = store.record()
    assert record is not None and "tokens" not in record
    assert record["client_id"] == ISSUED_CLIENT_ID  # registration kept
    assert auth.status()["connected"] is False


def test_terminal_error_keeps_newer_sign_in_from_another_process(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    newer = issuer.stored_record(expires_in=3600)
    real_read = store.read

    def read_then_switch() -> Any:
        # The competing process writes after our refresh token was presented
        # (and refused) and before the compare-and-clear reads the row.
        if issuer.token_posts("refresh_token") and store.record() == saved:
            store.put(newer)
        return real_read()

    store.read = read_then_switch  # type: ignore[method-assign]
    issuer.knobs.refresh_status = 400
    issuer.knobs.refresh_error = "refresh_token_reused"
    assert asyncio.run(auth.require_access_token()) == newer["tokens"]["access"]
    assert store.record() == newer


def test_invalid_client_keeps_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.refresh_status = 401
    issuer.knobs.refresh_error = "invalid_client"
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.REGISTRATION_REFUSED
    assert store.record() == saved


def test_server_error_is_transient_and_keeps_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.refresh_status = 503
    issuer.knobs.refresh_error = "temporarily_unavailable"
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert caught.value.transient
    assert store.record() == saved


def test_jwks_outage_does_not_spend_refresh_token(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.jwks_status = 503
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.KEYS_UNAVAILABLE
    assert not issuer.token_posts("refresh_token")
    assert store.record() == saved


def test_successor_id_token_for_another_account_clears_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_subject = "user-2"
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.RENEW_UNVERIFIED
    record = store.record()
    assert record is not None and "tokens" not in record


def test_successor_with_bad_signature_clears_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_key = "rogue"
    with pytest.raises(errors.OAuthError):
        asyncio.run(auth.require_access_token())
    assert "tokens" not in (store.record() or {})


def test_refresh_without_id_token_keeps_previous_one(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.refresh_omit_id_token = True
    asyncio.run(auth.require_access_token())
    record = store.record()
    assert record is not None and record["tokens"]["id"] == saved["tokens"]["id"]


def test_renewal_without_direct_scope_asks_for_consent(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_scope = "openid email"
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.CONSENT


def test_earliest_refresh_at_is_honoured(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer, earliest_refresh_at=time.time() + 600)
    store.put(saved)
    assert asyncio.run(auth.require_access_token()) == saved["tokens"]["access"]
    assert not issuer.token_posts("refresh_token")
    expired = expiring(issuer, expires_in=-5, earliest_refresh_at=time.time() + 600)
    store.put(expired)
    auth.vault.forget_cache()
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.RENEW_NOT_YET


def test_save_failure_keeps_renewed_tokens_in_memory(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    store.write_ok = False
    token = asyncio.run(auth.require_access_token())
    assert asyncio.run(auth.require_access_token()) == token
    assert len(issuer.token_posts("refresh_token")) == 1
