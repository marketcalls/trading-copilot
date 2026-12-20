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

Two app processes may share one data dir. :meth:`Vault.exclusive` takes an OS
file lock next to the database around every read-spend-write of the record,
and :meth:`Vault.replace_if` writes only if the row still holds what was read
(compare-and-swap), so a process never overwrites another one's fresh tokens.

A record issued by another issuer than :func:`constants.issuer` (a real
sign-in seen under the test-only issuer override, or the reverse) is screened
out as ``Stored(foreign=True)``: nothing here will refresh, revoke or hand out
its tokens.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.repositories import settings as settings_repo
from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.constants import HOST_ID_SETTING, SECRET_NAME, SPENT_DIGESTS_KEPT
from app.services.llm.oauth.interprocess import FileLock, StoreLock, ThreadLock
from app.services.llm.oauth.record import HOST_ID_PATTERN, Record, parse_record
from app.services.secrets_service import SecretsService, SecretUnavailableError

logger = logging.getLogger(__name__)

LOCK_WAIT_SECONDS = 40.0
LOCK_POLL_SECONDS = 0.05
LOCK_FILE_SUFFIX = ".chatgpt-signin.lock"


@dataclass(frozen=True, slots=True)
class Stored:
    """What the row holds: a record, nothing, or something that cannot be used.

    ``foreign`` means a valid record issued by another issuer origin; it is
    never used, refreshed or revoked here.
    """

    record: Record | None = None
    unreadable: bool = False
    foreign: bool = False


class RecordStore(Protocol):
    """Where the record lives. Every method is synchronous and thread safe."""

    def read(self) -> Stored: ...

    def write(self, record: Record | None) -> None: ...

    def write_if(self, record: Record | None, *, expected: Record | None) -> bool:
        """Write only while the stored record equals ``expected`` (compare-and-swap)."""
        ...

    def lock(self) -> StoreLock:
        """A lock shared with every process using the same storage."""
        ...

    def host_id(self) -> str: ...


class SecretsRecordStore:
    """The record in the ``secrets`` table and the host id in ``app_settings``."""

    def __init__(self, session_factory: sessionmaker[Session], secrets: SecretsService) -> None:
        self._factory = session_factory
        self._secrets = secrets
        self._lock_path = _lock_path(session_factory)
        self._local_lock = threading.Lock()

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

    def write_if(self, record: Record | None, *, expected: Record | None) -> bool:
        def matches(current: str | None) -> bool:
            parsed = parse_record(current) if current is not None else None
            return parsed == expected

        try:
            with self._factory() as db:
                return self._secrets.compare_and_set(
                    db, SECRET_NAME, None if record is None else record.dumps(), matches=matches
                )
        except (SQLAlchemyError, ValueError) as exc:
            logger.error("Could not save the ChatGPT sign-in: %s", type(exc).__name__)
            raise errors.OAuthError(errors.SAVE_FAILED) from None

    def lock(self) -> StoreLock:
        if self._lock_path is None:
            return ThreadLock(self._local_lock)
        return FileLock(self._lock_path)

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


def _lock_path(session_factory: sessionmaker[Session]) -> Path | None:
    """The lock file beside a file database, or None for an in-memory one."""
    bind = session_factory.kw.get("bind")
    url = getattr(bind, "url", None)
    database = getattr(url, "database", None)
    if not database or database == ":memory:":
        return None
    path = Path(database)
    return path.with_name(path.name + LOCK_FILE_SUFFIX)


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
        self._foreign_warned = False

    def screen(self, stored: Stored) -> Stored:
        """Hide a record that another issuer origin issued (see the module docstring)."""
        record = stored.record
        if record is not None and record.issuer != constants.issuer():
            if not self._foreign_warned:
                self._foreign_warned = True
                logger.warning(
                    "The saved ChatGPT sign-in was issued by another sign-in server; it is not used"
                )
            return Stored(foreign=True)
        return stored

    def read_row(self) -> Stored:
        """The row as stored now, screened, without touching the cache."""
        return self.screen(self.store.read())

    def current(self) -> Stored:
        """The cached record, loaded on first use.

        "Nothing stored" is not cached, so a sign-in saved by another process
        shows up on the next call.
        """
        with self._lock:
            cached = self._cache
        if cached is not None:
            return cached
        loaded = self.read_row()
        if loaded.foreign:
            return loaded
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
        row = self.read_row()
        if row.foreign:
            self.publish(None)
            return row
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

    def replace_if(self, record: Record | None, *, expected: Record | None) -> bool:
        """Write ``record`` only while the row still holds ``expected``; publish on success."""
        if not self.store.write_if(record, expected=expected):
            return False
        self.publish(record)
        return True

    @contextlib.asynccontextmanager
    async def exclusive(self, wait: float = LOCK_WAIT_SECONDS) -> AsyncIterator[None]:
        """Hold the cross-process lock for one read-spend-write of the record.

        Polls a non-blocking lock so the custody loop never freezes while
        another process holds it.

        Raises:
            OAuthError: BUSY when another process kept it for ``wait`` seconds.
        """
        lock = self.store.lock()
        deadline = time.monotonic() + wait
        try:
            acquired = lock.try_acquire()
        except OSError:
            raise errors.OAuthError(errors.SAVE_FAILED) from None
        while not acquired:
            if time.monotonic() >= deadline:
                raise errors.OAuthError(errors.BUSY)
            await asyncio.sleep(LOCK_POLL_SECONDS)
            acquired = lock.try_acquire()
        try:
            yield
        finally:
            lock.release()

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
