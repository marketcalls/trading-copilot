"""The fallback provider: models through an OpenAI API key.

The key is entered on the Settings page only, sealed in the ``secrets`` table
under ``openai:api_key`` (AES-256-GCM, AAD bound to the name and to the API
base it was entered for) and never written to .env, a template, a log or an
error message. The UI only ever sees its fingerprint.

The transport is the same guarded one as the plan's, without the plan rules:
the key goes only to ``POST /v1/responses`` and ``GET /v1/models`` on the
OpenAI API origin.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import endpoints
from app.services.llm.base import PROVIDER_KEY, PROVIDER_LABELS
from app.services.llm.listing import parse_api_models
from app.services.llm.responses_provider import ResponsesProvider
from app.services.llm.transport import TransportPolicy
from app.services.secrets_service import SecretInfo, SecretsService

logger = logging.getLogger(__name__)

SECRET_NAME: Final = "openai:api_key"  # noqa: S105 (a row name, not a secret)
MIN_KEY_LENGTH: Final = 20
MAX_KEY_LENGTH: Final = 512

NOT_CONFIGURED_SENTENCE: Final = "No OpenAI API key is stored. Add one on the Settings page."

KEY_POLICY: Final = TransportPolicy(
    label=PROVIDER_LABELS[PROVIDER_KEY],
    not_signed_in_message=NOT_CONFIGURED_SENTENCE,
)


def key_context() -> str:
    """The AAD context: a key opens only for the API base it was entered for."""
    return endpoints.api_base()


def validate_key(value: str) -> str | None:
    """A readable problem with ``value``, or None. Never echoes the value."""
    if not value:
        return "Enter an OpenAI API key."
    if len(value) > MAX_KEY_LENGTH:
        return "That value is too long to be an OpenAI API key."
    if len(value) < MIN_KEY_LENGTH:
        return "That value is too short to be an OpenAI API key."
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        return "The API key must not contain spaces or control characters."
    return None


def save_key(db: Session, secrets: SecretsService, value: str) -> SecretInfo:
    return secrets.put(db, SECRET_NAME, value, context=key_context())


def delete_key(db: Session, secrets: SecretsService) -> bool:
    return secrets.delete(db, SECRET_NAME)


def key_info(db: Session, secrets: SecretsService) -> SecretInfo | None:
    """Fingerprint and timestamps only, for the UI."""
    return secrets.info(db, SECRET_NAME)


class KeyCredential:
    """Reads the sealed key for every request, so a replaced key applies at once."""

    def __init__(self, session_factory: sessionmaker[Session], secrets: SecretsService) -> None:
        self._session_factory = session_factory
        self._secrets = secrets

    def get(self) -> str | None:
        with self._session_factory() as db:
            return self._secrets.get(db, SECRET_NAME, context=key_context(), upgrade=False)

    async def aget(self) -> str | None:
        # SQLite access is blocking; keep it off the event loop.
        return await asyncio.to_thread(self.get)

    def __deepcopy__(self, memo: dict[int, Any]) -> KeyCredential:
        return self


class OpenAIKeyProvider(ResponsesProvider):
    """Fallback provider used when the plan is not signed in or refuses."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        secrets: SecretsService,
        *,
        sync_inner: httpx.BaseTransport | None = None,
        async_inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            name=PROVIDER_KEY,
            credential=KeyCredential(session_factory, secrets),
            policy=KEY_POLICY,
            parser=parse_api_models,
            sync_inner=sync_inner,
            async_inner=async_inner,
        )
