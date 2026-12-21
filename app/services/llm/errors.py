"""Errors of the provider layer, and the scrubber for upstream messages.

Every message in this module is written for the user and never carries a
token, an API key or a request body. Upstream error text is passed through
``safe_message`` before it is shown or logged, because a provider could in
theory echo something sensitive back.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Final

from app.logging import redact
from app.services.llm.usage_limit import (
    UsageLimitState,
    code_from_text,
    describe_reset,
    is_limit_code,
)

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


# OpenAI's documented error codes for ChatGPT plan usage (developers.openai.com,
# siwc errors-and-recovery page), mapped to what the user should do. The
# wording follows OpenAlgo's services/agent/error_messages.py (AGPL-3.0),
# rewritten for this app's Settings page. Phase 5 run error handling uses
# :func:`plan_error_sentence` and :func:`explain_failure` too.
_PLAN_SIGN_IN_AGAIN: Final = (
    "Your ChatGPT sign-in is no longer valid. Sign in with ChatGPT again on the Settings page."
)
_PLAN_ANOTHER_MODEL: Final = (
    "Your ChatGPT plan cannot run this request with this model. Choose another model on the "
    "Settings page, Models tab."
)
_PLAN_LIMIT: Final = (
    "Your ChatGPT plan has reached its usage limit. Wait for it to reset, or add an OpenAI "
    "API key in Settings, Models tab, to keep working."
)
PLAN_LIMIT_SENTENCE: Final = _PLAN_LIMIT
# The one-click action offered with a usage limit: the key form on Settings > Models.
API_KEY_ACTION: Final[dict[str, str]] = {
    "href": "/settings?tab=models#openai-key-panel",
    "label": "Add an OpenAI API key",
}
PLAN_ERROR_SENTENCES: Final[dict[str, str]] = {
    "subscription_sharing_usage_limit_exceeded": _PLAN_LIMIT,
    "subscription_sharing_usage_unavailable": (
        "ChatGPT could not check your plan's usage right now. Try again in a few minutes."
    ),
    "subscription_sharing_user_not_eligible": (
        "This ChatGPT account's plan cannot be used from Trading Copilot. Check the plan in "
        "ChatGPT Settings, or add an OpenAI API key on the Settings page."
    ),
    "subscription_sharing_unsupported_capability": _PLAN_ANOTHER_MODEL,
    "subscription_sharing_route_not_supported": _PLAN_ANOTHER_MODEL,
    "subscription_sharing_invalid_user": _PLAN_SIGN_IN_AGAIN,
    "subscription_sharing_user_unavailable": (
        "ChatGPT cannot serve this account right now. Try again in a few minutes."
    ),
    "chatpass_v2_scope_not_authorized": (
        "This ChatGPT sign-in does not allow plan usage. Sign in with ChatGPT again on the "
        "Settings page and allow plan usage."
    ),
    "chatpass_v2_invalid_authorization_context": _PLAN_SIGN_IN_AGAIN,
}
# A plan 403 means the plan will not run this model or capability, not that
# the sign-in was revoked (OpenAlgo maps it the same way).
PLAN_FORBIDDEN_SENTENCE: Final = (
    "ChatGPT could not run the model chosen. Choose another model on the Settings page, Models tab."
)


def plan_error_sentence(code: str | None, retry_at: datetime | None = None) -> str | None:
    """The sentence for one of OpenAI's documented plan error codes, or None.

    For the usage limit, ``retry_at`` (when the server said the limit resets)
    is added as "You can try again after ...".
    """
    if not code:
        return None
    sentence = PLAN_ERROR_SENTENCES.get(code.strip().lower())
    if sentence is not None and is_limit_code(code):
        when = describe_reset(retry_at)
        return f"{sentence} {when}" if when else sentence
    return sentence


def explain_failure(
    status: int | None,
    code: str | None,
    message: str | None,
    *,
    plan: bool = False,
    retry_at: datetime | None = None,
) -> str:
    """One safe line for a failed model request: status, the plan code's advice, the text.

    ``plan`` adds the plan meaning of a bare 403. The code is kept in the line
    so the user (and a bug report) can see which plan rule refused.
    ``retry_at`` is the reset time of a usage limit, when known.
    """
    sentence = plan_error_sentence(code, retry_at)
    if sentence is None and plan and status == 403:
        sentence = PLAN_FORBIDDEN_SENTENCE
    text = safe_message(message) if message else ""
    head = f"HTTP {status}" if status is not None else ""
    if sentence is not None:
        label = f"{head} {code}".strip() if code else head
        return f"{label}: {sentence}" if label else sentence
    if head and text:
        return f"{head}: {text}"
    return head or text


class LLMError(Exception):
    """Base class. ``str()`` is a sentence the user can read."""


class ProviderUnavailableError(LLMError):
    """No provider is signed in or configured."""


class CredentialUnavailableError(LLMError):
    """A credential exists but cannot be used right now (for example a plan renewal
    that failed for a network or issuer outage). Never a reason to fall back to
    another provider, because that one may cost money."""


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


def plan_failure(
    detail: str | None, tap: Any = None, *, plan: bool = True
) -> dict[str, str] | None:
    """The run error payload for a plan or upstream model error, or None when it is not one.

    One mapping for every runner (the Analyst, Reflection, the Skill
    builder): the response tap's status, plan code and reset time when it
    saw the error, else the code implied by the upstream text (the usage
    limit sentence reaches some paths without its code). A usage limit gets
    the app's PLAN_LIMIT sentence with the reset time when known, never the
    upstream text written for a developer, and the one-click action to the
    API key form. A limit read from text alone is noted on the provider's
    usage-limit state, so Settings > Models shows "Limit reached", not
    "Ready". ``code`` is "plan_error" for a documented plan code, else
    "model_error".
    """
    text_code = code_from_text(detail)
    tap_error = tap is not None and bool(getattr(tap, "has_error", False))
    if not tap_error and text_code is None:
        return None
    code = (getattr(tap, "last_error_code", None) if tap is not None else None) or text_code
    retry_at = getattr(tap, "last_retry_at", None) if tap is not None else None
    status = getattr(tap, "last_status", None) if tap is not None else None
    state = getattr(tap, "usage_limit", None) if tap is not None else None
    if is_limit_code(code) and isinstance(state, UsageLimitState):
        info = state.active()
        if info is None:
            state.hit(retry_at)
        elif retry_at is None:
            retry_at = info.retry_at
    # A known plan code shows the app's sentence only: the upstream text of
    # the usage limit is addressed to a developer.
    text = explain_failure(status, code, detail or None, plan=plan, retry_at=retry_at)
    error = {
        "code": "plan_error" if plan_error_sentence(code) is not None else "model_error",
        "text": text or safe_message(detail) or "The model request failed.",
    }
    if is_limit_code(code):
        # One click to the key form; the key is never used without the user.
        error["action_href"] = API_KEY_ACTION["href"]
        error["action_label"] = API_KEY_ACTION["label"]
        if retry_at is not None:
            error["retry_at"] = retry_at.isoformat()
    return error


def limit_message(text: str | None, retry_at: datetime | None = None) -> str | None:
    """The app's PLAN_LIMIT sentence when ``text`` is the plan's usage-limit text, else None."""
    code = code_from_text(text)
    return plan_error_sentence(code, retry_at) if is_limit_code(code) else None
