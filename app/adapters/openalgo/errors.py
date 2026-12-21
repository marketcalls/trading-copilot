"""The one error type the OpenAlgo gateway raises.

The openalgo SDK never raises for HTTP problems: it returns a dict such as
``{"status": "error", "message": ..., "error_type": ...}`` (and ``history``
may return that dict instead of a DataFrame). The gateway turns every such
answer into a ``GatewayError`` so callers handle one exception type and never
inspect raw SDK dicts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from app.logging import redact

# Error types produced by the SDK (see docs/phase0-research.md, section b2).
SDK_ERROR_TYPES: Final[frozenset[str]] = frozenset(
    {
        "timeout_error",
        "connection_error",
        "http_error",
        "api_error",
        "json_error",
        "unknown_error",
        "no_data",
        "processing_error",
    }
)

# Error types added by the gateway itself.
NOT_CONFIGURED: Final = "not_configured"  # no API key saved yet
KEY_UNAVAILABLE: Final = "key_unavailable"  # key saved but cannot be decrypted
RATE_LIMITED: Final = "rate_limited"  # 429 or "busy" still failing after retries
INVALID_RESPONSE: Final = "invalid_response"  # answer did not match the documented shape
INVALID_REQUEST: Final = "invalid_request"  # we refused to send it (bad symbol, interval)
NO_DATA: Final = "no_data"
# The broker behind OpenAlgo refused its stored login (for example Zerodha's
# "Incorrect `api_key` or `access_token`" after the daily session ended).
# OpenAlgo passes it on as an HTTP 500 with a JSON body; the user has to log
# in to OpenAlgo again, nothing in the copilot can fix it.
BROKER_SESSION: Final = "broker_session_expired"
BROKER_SESSION_MESSAGE: Final = "OpenAlgo broker session expired: log in to OpenAlgo again."
_BROKER_AUTH: Final = re.compile(
    r"incorrect\W+api_key\W+or\W+access_token"
    r"|(?:invalid|expired)\W+(?:broker\W+)?(?:access|session)[\W_]+token"
    r"|(?:access|session)[\W_]+token\W+(?:is\W+)?(?:invalid|expired)",
    re.IGNORECASE,
)

# Server messages can be long HTML error pages; keep enough to diagnose.
_MAX_MESSAGE = 300


def clean_message(message: Any) -> str:
    """A short, redacted, single-line message that is safe to show and log."""
    text = message if isinstance(message, str) else repr(message)
    text = " ".join(text.split())
    text = redact(text)
    if len(text) > _MAX_MESSAGE:
        text = text[: _MAX_MESSAGE - 3] + "..."
    return text or "no message"


def is_broker_auth_failure(message: Any) -> bool:
    """True when an OpenAlgo error text says the broker refused its login."""
    return isinstance(message, str) and _BROKER_AUTH.search(message) is not None


class GatewayError(Exception):
    """An OpenAlgo call failed. ``error_type`` is a stable machine-readable code."""

    def __init__(self, error_type: str, message: str, *, status_code: int | None = None) -> None:
        self.error_type = error_type
        self.message = clean_message(message)
        self.status_code = status_code
        super().__init__(f"{error_type}: {self.message}")

    @property
    def is_no_data(self) -> bool:
        return self.error_type == NO_DATA

    @property
    def is_retryable(self) -> bool:
        """True for throttling answers: HTTP 429 or OpenAlgo's "busy" refusal.

        OpenAlgo answers 429 both for its per-route limiter and for the
        process-wide broker history gate ("busy"); a short backoff clears both.
        """
        if self.status_code == 429 or self.error_type == RATE_LIMITED:
            return True
        lowered = self.message.lower()
        return "busy" in lowered or "http 429" in lowered or "too many requests" in lowered

    def to_dict(self) -> dict[str, Any]:
        return {"error_type": self.error_type, "message": self.message}


def from_sdk_error(result: Mapping[str, Any]) -> GatewayError:
    """Build a GatewayError from an SDK error dict."""
    error_type = result.get("error_type")
    if not isinstance(error_type, str) or not error_type:
        error_type = "api_error"
    code = result.get("code")
    status_code = code if isinstance(code, int) else None
    message = result.get("message", "Unknown error")
    if is_broker_auth_failure(message if isinstance(message, str) else repr(message)):
        # The raw text is an HTTP status plus the broker's JSON body; the user
        # sees one sentence that says what to do.
        return GatewayError(BROKER_SESSION, BROKER_SESSION_MESSAGE, status_code=status_code)
    return GatewayError(error_type, message, status_code=status_code)
