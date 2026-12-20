"""The one error type the OpenAlgo gateway raises.

The openalgo SDK never raises for HTTP problems: it returns a dict such as
``{"status": "error", "message": ..., "error_type": ...}`` (and ``history``
may return that dict instead of a DataFrame). The gateway turns every such
answer into a ``GatewayError`` so callers handle one exception type and never
inspect raw SDK dicts.
"""

from __future__ import annotations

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
    return GatewayError(error_type, result.get("message", "Unknown error"), status_code=status_code)
