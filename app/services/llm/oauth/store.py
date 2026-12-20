"""Custody of the sign-in record: sealed in the secrets table, cached in memory.

The record is sealed whole with AES-256-GCM by :class:`SecretsService`, whose
associated data binds the ciphertext to the row name ``oauth:chatgpt_plan``:
a sealed value copied into another row does not open, and no other secret
row can be read as a sign-in.

:class:`Vault` keeps an in-memory copy so a request needing a token does no
database work, and re-reads the row (:meth:`Vault.latest`) before anything
spends a rotating refresh token, because a second process on the same
database may have rotated it since. Refresh tokens this process has
presented are remembered as SHA-256 digests (:class:`SpentTokens`) so a row
still holding one is recognised as stale rather than presented again.
"""

from __future__ import annotations

import collections
import hashlib
import logging
import threading
import uuid
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.repositories import settings as settings_repo
from app.services.llm.oauth import errors
from app.services.llm.oauth.constants import HOST_ID_SETTING, SECRET_NAME, SPENT_DIGESTS_KEPT
from app.services.llm.oauth.record import HOST_ID_PATTERN, Record, parse_record
from app.services.secrets_service import SecretsService, SecretUnavailableError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Stored:
    """What the row holds: a record, nothing, or something that cannot be read."""

    record: Record | None = None
    unreadable: bool = False


class RecordStore(Protocol):
    """Where the record lives. Every method is synchronous and thread safe."""

    def read(self) -> Stored: ...

    def write(self, record: Record | None) -> None: ...

    def host_id(self) -> str: ...


class SecretsRecordStore:
    """The record in the ``secrets`` table and the host id in ``app_settings``."""

    def __init__(self, session_factory: sessionmaker[Session], secrets: SecretsService) -> None:
        self._factory = session_factory
        self._secrets = secrets

    def read(self) -> Stored:
        try:
            with self._factory() as db:
                text = self._secrets.get(db, SECRET_NAME)
        except SecretUnavailableError:
            logger.error("The saved ChatGPT sign-in could not be opened")
            return Stored(unreadable=True)
        except SQLAlchemyError as exc:
            logger.error("Could not read the ChatGPT sign-in: %s", type(exc).__name__)
            raise errors.OAuthError(errors.UNEXPECTED) from None
        if text is None:
            return Stored()
        record = parse_record(text)
        if record is None:
            logger.error("The saved ChatGPT sign-in does not have the expected shape")
            return Stored(unreadable=True)
        return Stored(record=record)

    def write(self, record: Record | None) -> None:
        try:
            with self._factory() as db:
                if record is None:
                    self._secrets.delete(db, SECRET_NAME)
                else:
                    self._secrets.put(db, SECRET_NAME, record.dumps())
        except (SQLAlchemyError, ValueError) as exc:
            logger.error("Could not save the ChatGPT sign-in: %s", type(exc).__name__)
            raise errors.OAuthError(errors.SAVE_FAILED) from None

    def host_id(self) -> str:
        """This install's ``ext_agent_host_id``, created once and then kept.

        It outlives sign-out and "forget account", so OpenAI keeps seeing the
        same installation.
        """
        try:
            with self._factory() as db:
                value = settings_repo.get_value(db, HOST_ID_SETTING)
                if isinstance(value, str) and HOST_ID_PATTERN.fullmatch(value):
                    return value
                value = f"urn:uuid:{uuid.uuid4()}"
                settings_repo.set_value(db, HOST_ID_SETTING, value)
                db.commit()
                return value
        except SQLAlchemyError as exc:
            logger.error("Could not save the ChatGPT host id: %s", type(exc).__name__)
            raise errors.OAuthError(errors.SAVE_FAILED) from None


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class SpentTokens:
    """Digests of refresh tokens this process presented or revoked."""

    def __init__(self, keep: int = SPENT_DIGESTS_KEPT) -> None:
        self._lock = threading.Lock()
        self._digests: collections.deque[bytes] = collections.deque(maxlen=keep)

    def add(self, token: str) -> None:
        with self._lock:
            self._digests.append(token_digest(token))

    def __contains__(self, token: object) -> bool:
        if not isinstance(token, str):
            return False
        digest = token_digest(token)
        with self._lock:
            return digest in self._digests


class Vault:
    """The record as this process sees it."""

    def __init__(self, store: RecordStore) -> None:
        self.store = store
        self.spent = SpentTokens()
        self._lock = threading.Lock()
        self._cache: Stored | None = None

    def current(self) -> Stored:
        """The cached record, loaded on first use.

        "Nothing stored" is not cached, so a sign-in saved by another process
        shows up on the next call.
        """
        with self._lock:
            cached = self._cache
        if cached is not None:
            return cached
        loaded = self.store.read()
        if loaded.record is not None or loaded.unreadable:
            with self._lock:
                if self._cache is None:
                    self._cache = loaded
        return loaded

    def cached(self) -> Stored | None:
        """The cached copy without any database work (None when not loaded)."""
        with self._lock:
            return self._cache

    def latest(self) -> Stored:
        """The record to change, read again from the database.

        The cached copy wins only when the row still holds a refresh token
        this process already spent, which means saving its successor failed
        here; presenting the spent token again would end the sign-in.
        """
        cached = self.cached()
        have_cached = cached is not None and cached.record is not None
        row = self.store.read()
        if row.unreadable:
            return cached if cached is not None and have_cached else row
        if row.record is None:
            self.publish(None)
            return row
        if cached is not None and row.record == cached.record:
            return cached
        tokens = row.record.tokens
        stale = tokens is not None and tokens.refresh in self.spent
        if cached is not None and have_cached and stale:
            return cached
        if have_cached:
            logger.info("The saved ChatGPT sign-in changed outside this process; using it")
        self.publish(row.record)
        return row

    def persist(self, record: Record | None) -> None:
        """Write the record (None deletes it) and publish it on success."""
        self.store.write(record)
        self.publish(record)

    def keep(self, record: Record) -> None:
        """Persist a record this process must use even if the database refuses it.

        A refreshed token set has already spent the old refresh token, so
        losing it in memory too would end the sign-in.
        """
        try:
            self.persist(record)
        except errors.OAuthError:
            self.publish(record)
            logger.error("The ChatGPT sign-in was not saved; this process keeps its copy in memory")

    def publish(self, record: Record | None) -> None:
        with self._lock:
            self._cache = Stored(record=record) if record is not None else None

    def forget_cache(self) -> None:
        with self._lock:
            self._cache = None
