"""The sealed record: strict parsing, sealing in the secrets table, AAD binding."""

from __future__ import annotations

import json
import os
import time
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.crypto import SecretBox
from app.db.models import Secret
from app.db.repositories import settings as settings_repo
from app.services.llm.oauth.constants import HOST_ID_SETTING, SECRET_NAME
from app.services.llm.oauth.record import HOST_ID_PATTERN, Record, Tokens, parse_record
from app.services.llm.oauth.store import SecretsRecordStore, SpentTokens, Vault
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService

ACCESS = "at_fake_access_value_123456"
REFRESH = "rt_fake_refresh_value_123456"
ID_TOKEN = "fake.header.signature"
HOST_ID = "urn:uuid:00000000-0000-4000-8000-000000000001"
SCOPES = ("openid", "email", "offline_access", "chatgpt.tokens.use.direct")


def record(**changes: Any) -> Record:
    tokens = Tokens(
        access=ACCESS,
        refresh=REFRESH,
        id_token=ID_TOKEN,
        scopes=SCOPES,
        expires_at=time.time() + 3600,
    )
    values: dict[str, Any] = {
        "client_id": "app_issued_1",
        "subject": "user-1",
        "host_id": HOST_ID,
        "email": "trader@example.com",
        "tokens": tokens,
    }
    values.update(changes)
    return Record(**values)


@pytest.fixture
def secrets_service() -> SecretsService:
    return SecretsService(SecretBox.from_master(os.urandom(32), os.urandom(32)))


@pytest.fixture
def store(
    session_factory: sessionmaker[Session], secrets_service: SecretsService
) -> SecretsRecordStore:
    return SecretsRecordStore(session_factory, secrets_service)


def test_round_trip_through_the_secrets_table(store: SecretsRecordStore) -> None:
    saved = record()
    store.write(saved)
    assert store.read().record == saved


def test_row_holds_only_ciphertext(store: SecretsRecordStore, db: Session) -> None:
    store.write(record())
    row = db.scalar(select(Secret).where(Secret.name == SECRET_NAME))
    assert row is not None
    assert row.ciphertext.startswith("v1:")
    for plain in (ACCESS, REFRESH, ID_TOKEN, "user-1", "trader@example.com"):
        assert plain not in row.ciphertext
        assert plain not in row.fingerprint


def test_ciphertext_moved_to_another_row_does_not_open(
    store: SecretsRecordStore, db: Session, secrets_service: SecretsService
) -> None:
    store.write(record())
    secrets_service.put(db, OPENALGO_API_KEY, "fake-other-secret-value")
    source = db.scalar(select(Secret).where(Secret.name == SECRET_NAME))
    target = db.scalar(select(Secret).where(Secret.name == OPENALGO_API_KEY))
    assert source is not None and target is not None
    # Another row's ciphertext pasted into the sign-in row is unreadable, not a sign-in.
    source.ciphertext, target.ciphertext = target.ciphertext, source.ciphertext
    db.commit()
    assert store.read().unreadable is True
    assert store.read().record is None


def test_other_master_key_reads_as_unreadable(
    session_factory: sessionmaker[Session], store: SecretsRecordStore
) -> None:
    store.write(record())
    other = SecretsRecordStore(
        session_factory, SecretsService(SecretBox.from_master(os.urandom(32), os.urandom(32)))
    )
    assert other.read().unreadable is True


def test_tampered_ciphertext_is_unreadable(store: SecretsRecordStore, db: Session) -> None:
    store.write(record())
    row = db.scalar(select(Secret).where(Secret.name == SECRET_NAME))
    assert row is not None
    row.ciphertext = row.ciphertext[:-4] + (
        "AAAA" if not row.ciphertext.endswith("AAAA") else "BBBB"
    )
    db.commit()
    assert store.read().unreadable is True


def test_valid_json_of_wrong_shape_is_unreadable(
    store: SecretsRecordStore, db: Session, secrets_service: SecretsService
) -> None:
    secrets_service.put(db, SECRET_NAME, json.dumps({"hello": "world"}))
    assert store.read().unreadable is True


def test_write_none_deletes(store: SecretsRecordStore) -> None:
    store.write(record())
    store.write(None)
    stored = store.read()
    assert stored.record is None and not stored.unreadable


def test_host_id_created_once_and_kept(store: SecretsRecordStore, db: Session) -> None:
    first = store.host_id()
    assert HOST_ID_PATTERN.fullmatch(first)
    assert store.host_id() == first
    assert settings_repo.get_value(db, HOST_ID_SETTING) == first


def test_record_repr_hides_tokens_and_identity() -> None:
    text = repr(record())
    for secret in (ACCESS, REFRESH, ID_TOKEN, "user-1", "trader@example.com"):
        assert secret not in text


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(client_id="dynamic_agent_client"),
        lambda r: r.update(client_id="has space"),
        lambda r: r.pop("subject"),
        lambda r: r.update(host_id="not-a-urn"),
        lambda r: r.update(email=""),
        lambda r: r["tokens"].pop("access"),
        lambda r: r["tokens"].update(refresh=""),  # direct scope needs a refresh token
        lambda r: r["tokens"].update(expires_at="soon"),
        lambda r: r["tokens"].update(expires_at=True),
        lambda r: r["tokens"].update(scopes="openid"),
        lambda r: r["tokens"].update(scopes=[]),
        lambda r: r["tokens"].update(earliest_refresh_at="x"),
        lambda r: r.update(tokens="nope"),
    ],
)
def test_parse_refuses_malformed_records(mutate: Any) -> None:
    raw = record().to_json()
    mutate(raw)
    assert parse_record(json.dumps(raw)) is None


def test_parse_refuses_non_json() -> None:
    assert parse_record("not json") is None
    assert parse_record("[]") is None


def test_record_without_tokens_parses() -> None:
    raw = record().without_tokens().to_json()
    parsed = parse_record(json.dumps(raw))
    assert parsed is not None and parsed.tokens is None


def test_dumps_is_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fixed clock: record() reads time.time(), and two reads can differ.
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    assert record().dumps() == record().dumps()
    assert json.loads(record().dumps())["tokens"]["refresh"] == REFRESH


def test_spent_tokens_keep_digests_only() -> None:
    spent = SpentTokens(keep=2)
    spent.add("a-token")
    assert "a-token" in spent
    assert "other" not in spent
    assert all(isinstance(d, bytes) and b"a-token" not in d for d in spent._digests)
    spent.add("b")
    spent.add("c")
    assert "a-token" not in spent  # bounded


def test_vault_caches_and_rereads(store: SecretsRecordStore) -> None:
    vault = Vault(store)
    assert vault.current().record is None
    saved = record()
    store.write(saved)
    assert vault.current().record == saved  # "nothing" was not cached
    assert vault.cached() is not None
    changed = record(email="other@example.com")
    store.write(changed)
    assert vault.current().record == saved  # served from memory
    assert vault.latest().record == changed  # re-read picks up the change
    assert vault.current().record == changed
