"""Errors of the provider layer, and the scrubber for upstream messages.

Every message in this module is written for the user and never carries a
token, an API key or a request body. Upstream error text is passed through
``safe_message`` before it is shown or logged, because a provider could in
theory echo something sensitive back.
"""

from __future__ import annotations

import re

from app.logging import redact

MAX_MESSAGE_LENGTH = 300

# Shapes that look like credentials: OpenAI keys, JWTs (plan access tokens are
# JWTs) and long opaque runs. Masked even if they arrive without a key name.
_CREDENTIAL_SHAPES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+)?"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"[A-Za-z0-9_-]{48,}"),
)


def safe_message(text: object, *, limit: int = MAX_MESSAGE_LENGTH) -> str:
    """A short, credential-free version of ``text`` for the UI and logs."""
    value = redact(str(text or ""))
    for pattern in _CREDENTIAL_SHAPES:
        value = pattern.sub("[REDACTED]", value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 3] + "..."


class LLMError(Exception):
    """Base class. ``str()`` is a sentence the user can read."""


class ProviderUnavailableError(LLMError):
    """No provider is signed in or configured."""


class ModelListError(LLMError):
    """The live model list could not be read."""


class ProviderAuthError(ModelListError):
    """The backend refused the credential (HTTP 401 or 403)."""


class PlanRequestError(LLMError, ValueError):
    """A ChatGPT plan request this app will not send (plan rules)."""


class ModelNotFoundError(LLMError, LookupError):
    """The slug is not in the provider's current model list."""


class VisionNotSupportedError(LLMError):
    """An image was attached for a model that is not known to accept images.

    ``suggestion`` names a vision-capable model to offer as a one-click switch,
    so the caller can warn instead of silently dropping the image.
    """

    def __init__(self, message: str, *, slug: str, suggestion: str | None) -> None:
        super().__init__(message)
        self.slug = slug
        self.suggestion = suggestion
