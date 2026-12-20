"""Sign-in hardening: serialised starts, listener failures, issuer pinning,
cross-process refresh, revocation of unkept tokens, ended reasons, and the
transient / absent distinction of the access token."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import oauth
from app.services.llm.oauth import constants, errors, flow, listener
from app.services.llm.oauth.service import ChatGptAuth
from app.services.llm.oauth.store import SecretsRecordStore
from app.services.secrets_service import SecretsService
from tests.fakes.fake_siwc import (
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


def listener_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "chatgpt-sign-in" and t.is_alive()]


def wait_for(predicate: Any, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def wait_state(auth: ChatGptAuth, seconds: float = 10.0) -> str:
    wait_for(lambda: auth.flow.status().state != flow.WAITING, seconds)
    return auth.flow.status().state


def expiring(issuer: SyntheticIssuer, **kwargs: Any) -> dict[str, Any]:
    return issuer.stored_record(expires_in=kwargs.pop("expires_in", 30), **kwargs)


# 1. Starts are serialised.


def test_concurrent_starts_leave_one_listener_and_cancel_stops_it(auth: ChatGptAuth) -> None:
    before = len(listener_threads())
    barrier = threading.Barrier(4)
    urls: list[str] = []

    def start() -> None:
        barrier.wait()
        urls.append(auth.start_sign_in())

    threads = [threading.Thread(target=start) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert len(urls) == 4
    wait_for(lambda: len(listener_threads()) == before + 1)
    assert auth.cancel() is True
    wait_for(lambda: len(listener_threads()) == before)


def test_a_replaced_flow_never_commits(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    first = auth.start_sign_in()
    callback = issuer.approve(first)
    auth.start_sign_in()  # the newest click wins; the first listener closes
    with pytest.raises(OSError):
        browser_get(callback, timeout=2)
    assert store.record() is None
    assert not issuer.token_posts("authorization_code")
    auth.cancel()


# 2. The listener survives per-connection accept errors.


class _FlakySocket:
    """Wraps a listening socket; ``accept`` raises the queued errors first."""

    def __init__(self, sock: socket.socket, failures: list[OSError]) -> None:
        self._sock = sock
        self._failures = failures

    def accept(self) -> tuple[socket.socket, Any]:
        if self._failures:
            raise self._failures.pop(0)
        return self._sock.accept()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionResetError(errno.ECONNRESET, "reset"),
        ConnectionAbortedError(errno.ECONNABORTED, "aborted"),
        InterruptedError(errno.EINTR, "interrupted"),
        OSError(errno.EMFILE, "too many files"),
        OSError(10054, "WSAECONNRESET"),
    ],
)
def test_accept_errors_of_one_connection_are_transient(exc: OSError) -> None:
    assert listener.accept_error_is_transient(exc)


@pytest.mark.parametrize("code", [errno.EBADF, errno.ENOTSOCK, errno.EINVAL])
def test_a_broken_listening_socket_is_fatal(code: int) -> None:
    assert not listener.accept_error_is_transient(OSError(code, "broken"))


def test_listener_keeps_waiting_after_a_reset_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    real_bind = listener.bind
    monkeypatch.setattr(
        listener,
        "bind",
        lambda port: _FlakySocket(real_bind(port), [ConnectionResetError(errno.ECONNRESET, "x")]),
    )
    got: list[dict[str, str]] = []
    expired = threading.Event()
    failed = threading.Event()
    instance = listener.CallbackListener(
        state="s" * 43,
        on_callback=got.append,
        on_expire=expired.set,
        on_failure=failed.set,
        preferred_port=0,
    )
    port = instance.start()
    time.sleep(0.3)
    status, _page = browser_get(f"http://127.0.0.1:{port}/auth/callback?code=c&state={'s' * 43}")
    assert status == 200
    wait_for(lambda: bool(got))
    assert not expired.is_set() and not failed.is_set()


def test_a_broken_listener_reports_a_failure_not_an_expiry(
    auth: ChatGptAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_bind = listener.bind
    monkeypatch.setattr(
        listener, "bind", lambda port: _FlakySocket(real_bind(port), [OSError(errno.ENOTSOCK, "x")])
    )
    auth.start_sign_in()
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.LISTENER_FAILED


# 3. The record is pinned to its issuer.


def production_record(issuer: SyntheticIssuer) -> dict[str, Any]:
    """A record as a production sign-in saved it (no issuer field: OpenAI)."""
    record = expiring(issuer)
    record.pop("issuer")
    return record


def test_sign_in_records_the_issuer(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    url = auth.start_sign_in()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.AUTHORIZED
    record = store.record()
    assert record is not None and record["issuer"] == issuer.origin


def test_a_production_record_is_never_refreshed_under_the_test_issuer(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = production_record(issuer)
    store.put(saved)
    assert asyncio.run(auth.get_access_token()) is None
    with pytest.raises(errors.OAuthError) as caught:
        asyncio.run(auth.require_access_token())
    assert str(caught.value) == errors.FOREIGN_ISSUER
    assert not issuer.token_posts("refresh_token")
    assert issuer.refresh_presented == []
    status = auth.status()
    assert status["foreign"] is True and status["connected"] is False
    assert status["message"] == errors.FOREIGN_ISSUER
    assert store.record() == saved  # the real sign-in is left alone


def test_a_foreign_record_is_never_revoked_and_blocks_a_new_sign_in(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = production_record(issuer)
    store.put(saved)
    with pytest.raises(errors.OAuthError) as caught:
        auth.start_sign_in()
    assert str(caught.value) == errors.FOREIGN_ISSUER
    result = auth.disconnect()
    assert result.removed is False
    assert issuer.revoked == [] and store.record() == saved
    forgotten = auth.disconnect(forget_account=True)
    assert forgotten.removed is True and issuer.revoked == []
    assert store.record() is None


def test_the_record_issuer_round_trips_and_defaults_to_openai() -> None:
    from app.services.llm.oauth.record import parse_record

    base = {
        "client_id": ISSUED_CLIENT_ID,
        "subject": "user-1",
        "host_id": "urn:uuid:00000000-0000-4000-8000-000000000001",
    }
    old = parse_record(json.dumps(base))
    assert old is not None and old.issuer == constants.PRODUCTION_ISSUER
    pinned = parse_record(json.dumps({**base, "issuer": "http://127.0.0.1:9"}))
    assert pinned is not None and json.loads(pinned.dumps())["issuer"] == "http://127.0.0.1:9"
    assert parse_record(json.dumps({**base, "issuer": 7})) is None


# 4. Cross-process refresh.


def test_two_processes_on_one_store_present_the_refresh_token_once(
    issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    issuer.knobs.refresh_delay = 0.3
    first = ChatGptAuth(store, preferred_port=0)
    second = ChatGptAuth(store, preferred_port=0)
    results: list[str] = []
    try:
        threads = [
            threading.Thread(target=lambda a=a: results.append(a.require_access_token_sync()))
            for a in (first, second)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
    finally:
        first.close()
        second.close()
    assert len(issuer.token_posts("refresh_token")) == 1
    assert len(results) == 2 and len(set(results)) == 1
    record = store.record()
    assert record is not None and record["tokens"]["access"] == results[0]


def test_two_processes_on_one_database_share_the_file_lock(
    issuer: SyntheticIssuer,
    session_factory: sessionmaker[Session],
    secrets_service: SecretsService,
) -> None:
    one = SecretsRecordStore(session_factory, secrets_service)
    two = SecretsRecordStore(session_factory, secrets_service)
    first, second = one.lock(), two.lock()
    assert first.try_acquire()
    try:
        assert not second.try_acquire()
    finally:
        first.release()
    assert second.try_acquire()
    second.release()


def test_compare_and_clear_never_overwrites_a_row_written_in_between(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = expiring(issuer)
    store.put(saved)
    newer = issuer.stored_record(expires_in=3600)
    # The competing process writes between our compare and our write.
    store.before_conditional_write = lambda: store.put(newer)
    issuer.knobs.refresh_status = 400
    issuer.knobs.refresh_error = "refresh_token_reused"
    assert asyncio.run(auth.require_access_token()) == newer["tokens"]["access"]
    assert store.record() == newer


def test_secrets_store_compare_and_set(
    session_factory: sessionmaker[Session], secrets_service: SecretsService, issuer: SyntheticIssuer
) -> None:
    from app.services.llm.oauth.record import parse_record

    store = SecretsRecordStore(session_factory, secrets_service)
    first = parse_record(json.dumps(issuer.stored_record()))
    second = parse_record(json.dumps(issuer.stored_record()))
    assert first is not None and second is not None
    assert store.write_if(first, expected=None)
    assert not store.write_if(second, expected=None)  # the row is no longer empty
    assert store.read().record == first
    assert store.write_if(first.without_tokens("refused"), expected=first)
    assert not store.write_if(second, expected=first)  # changed since
    cleared = store.read().record
    assert cleared is not None and cleared.tokens is None and cleared.ended == "refused"


@pytest.fixture
def secrets_service() -> SecretsService:
    import os

    from app.core.crypto import SecretBox

    return SecretsService(SecretBox.from_master(os.urandom(32), os.urandom(32)))


# 5. Tokens a sign-in did not keep are revoked.


def test_a_different_account_is_refused_and_its_tokens_revoked(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    saved = issuer.stored_record(subject="user-1")
    store.put(saved)
    url = auth.start_sign_in()
    browser_get(issuer.approve(url, subject="user-2"))
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.DIFFERENT_ACCOUNT
    assert store.record() == saved
    revoked = [form["token"] for form in issuer.revoked]
    assert len(revoked) == 1 and revoked[0] != saved["tokens"]["refresh"]
    assert revoked[0].startswith("rt_")


def test_a_failed_save_revokes_the_new_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.write_ok = False
    url = auth.start_sign_in()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.SAVE_FAILED
    assert len(issuer.revoked) == 1


def test_a_sign_in_changed_meanwhile_revokes_the_new_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    url = auth.start_sign_in()
    # Another process saves a sign-in while this one waits.
    store.put(issuer.stored_record())
    auth.vault.forget_cache()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.CHANGED_DURING
    assert len(issuer.revoked) == 1


def test_an_unverifiable_id_token_revokes_the_new_tokens(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    issuer.knobs.exchange_key = "rogue"
    url = auth.start_sign_in()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.FAILED
    assert auth.flow.status().message == errors.UNVERIFIED
    assert len(issuer.revoked) == 1 and store.record() is None


def test_a_successful_sign_in_revokes_nothing(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    url = auth.start_sign_in()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.AUTHORIZED
    assert issuer.revoked == []


# 6. Transient trouble is not "not signed in".


def test_transient_renewal_failure_raises_instead_of_none(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_status = 503
    issuer.knobs.refresh_error = "server_error"
    with pytest.raises(errors.TransientAuthError) as caught:
        asyncio.run(auth.get_access_token())
    assert str(caught.value) == errors.RENEW_LATER
    assert auth.plan_ready() is True  # the sign-in is still there


def test_plan_ready_without_a_sign_in(auth: ChatGptAuth, store: MemoryStore) -> None:
    assert auth.plan_ready() is False
    assert asyncio.run(auth.get_access_token()) is None


def test_plan_ready_needs_plan_usage(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record(scopes=["openid", "email"]))
    assert auth.plan_ready() is False


# 24. Why the tokens were cleared is kept and shown.


def test_a_terminal_refresh_error_says_why_the_sign_in_ended(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_status = 400
    issuer.knobs.refresh_error = "invalid_grant"
    with pytest.raises(errors.OAuthError):
        asyncio.run(auth.require_access_token())
    record = store.record()
    assert record is not None and record["ended"] == "refused" and "tokens" not in record
    status = auth.status()
    assert status["signed_in"] is False and status["account_saved"] is True
    assert status["ended"] is True and status["message"] == errors.SIGN_IN_AGAIN


def test_a_user_sign_out_is_not_reported_as_ended(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(issuer.stored_record())
    auth.disconnect()
    status = auth.status()
    assert status["account_saved"] is True and status["ended"] is False
    assert status["message"] == errors.SIGN_IN


def test_a_new_sign_in_clears_the_ended_reason(
    auth: ChatGptAuth, issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    store.put(expiring(issuer))
    issuer.knobs.refresh_status = 400
    with pytest.raises(errors.OAuthError):
        asyncio.run(auth.require_access_token())
    issuer.knobs.refresh_status = None
    url = auth.start_sign_in()
    browser_get(issuer.approve(url))
    assert wait_state(auth) == flow.AUTHORIZED
    record = store.record()
    assert record is not None and "ended" not in record


# 8 and 18. A finished sign-in notifies listeners (the model list refresh).


def test_sign_in_listeners_run_after_a_successful_sign_in(
    issuer: SyntheticIssuer, store: MemoryStore
) -> None:
    calls: list[int] = []

    def listener_callback() -> None:
        calls.append(1)

    service = oauth.configure_with_store(store, preferred_port=0)
    oauth.add_sign_in_listener(listener_callback)
    try:
        url = service.start_sign_in()
        browser_get(issuer.approve(url))
        assert wait_state(service) == flow.AUTHORIZED
        wait_for(lambda: calls == [1])
        # A refused sign-in does not notify.
        url = service.start_sign_in()
        browser_get(issuer.approve(url, deny=True))
        assert wait_state(service) == flow.FAILED
        time.sleep(0.2)
        assert calls == [1]
    finally:
        oauth.remove_sign_in_listener(listener_callback)
        oauth.shutdown()
