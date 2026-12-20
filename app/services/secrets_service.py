"""Sealed user secrets: the OpenAlgo API key, the ChatGPT sign-in, the OpenAI API key.

``get`` returns plaintext and is for server code only: routes and templates
must use ``info`` or ``fingerprint``, never ``get``. Nothing in this module
logs a secret value or a ciphertext.

A secret may be bound to a context (the OpenAlgo API key is bound to the
OpenAlgo host it was entered for). The context goes into the AES-GCM
associated data, so ``get`` with any other context fails: changing the host
can never make the app send the stored key somewhere else.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy.orm import Session

from app.core.crypto import TOKEN_VERSION, CryptoError, SecretBox, fingerprint, token_version
from app.db.models import Secret
from app.db.repositories import secrets as secrets_repo

logger = logging.getLogger(__name__)

OPENALGO_API_KEY: Final = "openalgo_api_key"
# Owned by app.services.llm.oauth (constants.SECRET_NAME); named here so every
# row name the app uses is listed in one place. A test keeps the two equal.
CHATGPT_OAUTH: Final = "oauth:chatgpt_plan"

_NAME = re.compile(r"^[a-z0-9_.:-]{1,64}$")
MAX_SECRET_LENGTH = 16 * 1024


class SecretUnavailableError(Exception):
    """The secret exists but cannot be opened (for example the key changed)."""


@dataclass(frozen=True, slots=True)
class SecretInfo:
    """What the UI may know about a secret. No plaintext, no ciphertext."""

    name: str
    fingerprint: str
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None


ChangeListener = Callable[[str], None]


def _check_name(name: str) -> None:
    if not _NAME.match(name):
        raise ValueError("secret name must match [a-z0-9_.:-]{1,64}")


class SecretsService:
    def __init__(self, box: SecretBox) -> None:
        self._box = box
        self._listeners: list[ChangeListener] = []

    def subscribe(self, listener: ChangeListener) -> None:
        """Call ``listener(name)`` after a secret is stored or deleted."""
        self._listeners.append(listener)

    def put(
        self, db: Session, name: str, plaintext: str, *, context: str | None = None
    ) -> SecretInfo:
        _check_name(name)
        value = plaintext.strip()
        if not value:
            raise ValueError("secret must not be empty")
        if len(value) > MAX_SECRET_LENGTH:
            raise ValueError("secret is too long")
        row = secrets_repo.upsert(
            db,
            name,
            ciphertext=self._box.seal(name, value, context),
            kid=self._box.kid,
            fingerprint=fingerprint(value),
        )
        db.commit()
        logger.info("Stored secret %s (%s)", name, row.fingerprint)
        self._notify(name)
        return _info(row)

    def get(
        self, db: Session, name: str, *, context: str | None = None, upgrade: bool = True
    ) -> str | None:
        """Plaintext for server-side use, or None if not stored.

        Raises SecretUnavailableError if the stored token cannot be opened:
        COPILOT_ENCRYPTION_KEY or COPILOT_SALT changed, or the secret is
        bound to a different ``context``. The caller should ask the user to
        enter the secret again.

        A secret stored before context binding existed (a v1 token) is read
        once and re-sealed bound to ``context``, so old installs upgrade in
        place without asking for the key again (``upgrade=False`` skips the
        write, for read-only callers such as the live smoke test).
        """
        _check_name(name)
        row = secrets_repo.get_by_name(db, name)
        if row is None:
            return None
        try:
            plaintext = self._box.open(name, row.ciphertext, context)
        except CryptoError as exc:
            logger.warning("Secret %s could not be opened: %s", name, exc)
            raise SecretUnavailableError(name) from exc
        if upgrade and context is not None and token_version(row.ciphertext) == TOKEN_VERSION:
            row.ciphertext = self._box.seal(name, plaintext, context)
            row.kid = self._box.kid
            db.commit()
            logger.info("Secret %s re-sealed bound to its context", name)
        return plaintext

    def compare_and_set(
        self,
        db: Session,
        name: str,
        plaintext: str | None,
        *,
        matches: Callable[[str | None], bool],
        context: str | None = None,
    ) -> bool:
        """Store ``plaintext`` (None deletes) only if the current value ``matches``.

        ``matches`` gets the current plaintext (None when the row is absent or
        cannot be opened) and decides whether the write may go ahead. The write
        itself is conditional on the ciphertext that was read, so a value that
        another process wrote in between is never overwritten.

        Returns:
            True when the write happened.
        """
        _check_name(name)
        row = secrets_repo.get_by_name(db, name)
        current: str | None = None
        if row is not None:
            try:
                current = self._box.open(name, row.ciphertext, context)
            except CryptoError:
                current = None
        if not matches(current):
            return False
        if row is None:
            if plaintext is None:
                return True
            self.put(db, name, plaintext, context=context)
            return True
        expected = row.ciphertext
        # The row object would otherwise be flushed over the conditional write.
        db.expunge(row)
        if plaintext is None:
            done = secrets_repo.delete_if(db, name, expected=expected)
        else:
            value = plaintext.strip()
            if not value or len(value) > MAX_SECRET_LENGTH:
                raise ValueError("secret must be non-empty and not too long")
            done = secrets_repo.replace_if(
                db,
                name,
                expected=expected,
                ciphertext=self._box.seal(name, value, context),
                kid=self._box.kid,
                fingerprint=fingerprint(value),
            )
        if not done:
            db.rollback()
            return False
        db.commit()
        logger.info("Updated secret %s (compare-and-set)", name)
        self._notify(name)
        return True

    def has(self, db: Session, name: str) -> bool:
        _check_name(name)
        return secrets_repo.get_by_name(db, name) is not None

    def info(self, db: Session, name: str) -> SecretInfo | None:
        _check_name(name)
        row = secrets_repo.get_by_name(db, name)
        return None if row is None else _info(row)

    def fingerprint(self, db: Session, name: str) -> str | None:
        info = self.info(db, name)
        return None if info is None else info.fingerprint

    def delete(self, db: Session, name: str) -> bool:
        _check_name(name)
        deleted = secrets_repo.delete_by_name(db, name)
        db.commit()
        if deleted:
            logger.info("Deleted secret %s", name)
            self._notify(name)
        return deleted

    def touch_last_used(self, db: Session, name: str) -> None:
        _check_name(name)
        secrets_repo.touch_last_used(db, name)
        db.commit()

    def _notify(self, name: str) -> None:
        for listener in self._listeners:
            try:
                listener(name)
            except Exception:
                logger.exception("Secrets listener failed for %s", name)


def _info(row: Secret) -> SecretInfo:
    return SecretInfo(
        name=row.name,
        fingerprint=row.fingerprint,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_used_at=row.last_used_at,
    )
