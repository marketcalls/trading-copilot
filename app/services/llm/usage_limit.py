"""The ChatGPT plan's usage limit: detection, reset time and the provider's state.

The plan reports its usage limit in two ways:

* an HTTP error (usually 429) whose JSON body carries the code
  ``subscription_sharing_usage_limit_exceeded``;
* an HTTP 200 ``/v1/responses`` stream whose first events are an ``error``
  or ``response.failed`` event carrying the same code. Agno keeps only the
  message text of such an event ("The ChatGPT user has reached their
  Subscription Sharing usage limit. Ask the user to try again ... or use an
  API key instead.", which is addressed to a developer), so the guarded
  transport reads the stream itself (see :class:`SseErrorScanner`).

When the server says when the limit resets (a ``Retry-After`` header, or a
``resets_at`` / ``resets_in_seconds`` style field in the error), that time is
kept and shown to the user. :class:`UsageLimitState` is owned by the plan
provider and shared by every tap it creates, so the Settings page can show
"Limit reached" on the provider badge after any agent, probe or test hit it.
A later completed response clears it. Nothing here falls back to another
provider: the API key is offered to the user as an action, never used
silently.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Final

LIMIT_CODES: Final = frozenset({"subscription_sharing_usage_limit_exceeded"})
# The upstream sentence, for a run error that reached us without its code.
_LIMIT_TEXT: Final = re.compile(r"subscription\s+sharing\s+usage\s+limit", re.IGNORECASE)
# When no reset time is known, the badge keeps "Limit reached" this long
# unless a completed response clears it first.
UNKNOWN_RESET_HOLD: Final = timedelta(hours=6)
# A reset time further out than this is treated as unknown (a bad field).
MAX_RESET_AHEAD: Final = timedelta(days=31)
# Fields that may carry an absolute reset time (epoch seconds or ISO 8601).
_AT_FIELDS: Final = ("resets_at", "reset_at", "retry_at", "limit_resets_at")
# Fields that may carry a relative reset time in seconds.
_IN_FIELDS: Final = (
    "resets_in_seconds",
    "reset_in_seconds",
    "resets_in",
    "reset_in",
    "retry_after",
    "retry_after_seconds",
)
# One SSE line kept at most while waiting for its end (a completed response
# can be large; it is skipped, never buffered without bound).
MAX_LINE_BYTES: Final = 2_000_000

Clock = Callable[[], datetime]


def _now() -> datetime:
    return datetime.now(UTC)


def is_limit_code(code: str | None) -> bool:
    return bool(code) and str(code).strip().lower() in LIMIT_CODES


def code_from_text(text: str | None) -> str | None:
    """The limit code when ``text`` is the plan's usage-limit sentence without its code."""
    if text and _LIMIT_TEXT.search(text):
        return "subscription_sharing_usage_limit_exceeded"
    return None


def _as_aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_at(value: Any) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        # Epoch seconds (or milliseconds from some servers).
        seconds = float(value) / 1000.0 if value > 10_000_000_000 else float(value)
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            return _parse_at(float(text))
        try:
            return _as_aware(datetime.fromisoformat(text.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _parse_seconds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and re.fullmatch(r"\s*\d+(\.\d+)?\s*", value):
        return float(value)
    return None


def _from_retry_after(headers: Mapping[str, str] | None, now: datetime) -> datetime | None:
    if not headers:
        return None
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    millis = _parse_seconds(lowered.get("retry-after-ms"))
    if millis is not None:
        return now + timedelta(milliseconds=millis)
    raw = lowered.get("retry-after")
    if not raw:
        return None
    seconds = _parse_seconds(raw)
    if seconds is not None:
        return now + timedelta(seconds=seconds)
    try:
        return _as_aware(parsedate_to_datetime(raw))
    except (TypeError, ValueError, IndexError):
        return None


def _from_fields(source: Any, now: datetime) -> datetime | None:
    if not isinstance(source, Mapping):
        return None
    for name in _AT_FIELDS:
        found = _parse_at(source.get(name))
        if found is not None:
            return found
    for name in _IN_FIELDS:
        seconds = _parse_seconds(source.get(name))
        if seconds is not None:
            return now + timedelta(seconds=seconds)
    return None


def reset_time(
    *,
    headers: Mapping[str, str] | None = None,
    payloads: tuple[Any, ...] = (),
    now: datetime | None = None,
) -> datetime | None:
    """When the limit resets, from the response headers or the error's fields, or None.

    A time in the past or implausibly far ahead is ignored (unknown).
    """
    current = now or _now()
    found = _from_retry_after(headers, current)
    for payload in payloads:
        if found is not None:
            break
        found = _from_fields(payload, current)
    if found is None or found <= current or found - current > MAX_RESET_AHEAD:
        return None
    return found.astimezone(UTC)


def describe_reset(retry_at: datetime | None, now: datetime | None = None) -> str:
    """ "You can try again after 2026-12-21 03:00 UTC (in about 2 h 15 min)." or ""."""
    if retry_at is None:
        return ""
    current = now or _now()
    at = _as_aware(retry_at).astimezone(UTC)
    left = at - current
    if left.total_seconds() <= 0:
        return ""
    minutes = max(1, int((left.total_seconds() + 59) // 60))
    hours, mins = divmod(minutes, 60)
    span = f"{hours} h {mins} min" if hours and mins else f"{hours} h" if hours else f"{mins} min"
    return f"You can try again after {at.strftime('%Y-%m-%d %H:%M')} UTC (in about {span})."


@dataclass(frozen=True, slots=True)
class LimitInfo:
    """An active usage limit: when it was seen, and when it resets if the server said."""

    seen_at: datetime
    retry_at: datetime | None

    def until_text(self) -> str:
        if self.retry_at is None:
            return ""
        return _as_aware(self.retry_at).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


class UsageLimitState:
    """The plan provider's last usage-limit hit, shared by all of its taps (thread safe)."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or _now
        self._lock = threading.Lock()
        self._info: LimitInfo | None = None

    def __deepcopy__(self, memo: dict[int, Any]) -> UsageLimitState:
        return self

    def hit(self, retry_at: datetime | None) -> None:
        with self._lock:
            self._info = LimitInfo(seen_at=self._clock(), retry_at=retry_at)

    def clear(self) -> None:
        with self._lock:
            self._info = None

    def active(self) -> LimitInfo | None:
        """The limit in force now, or None (it reset, or a later response completed)."""
        with self._lock:
            info = self._info
            if info is None:
                return None
            now = self._clock()
            if info.retry_at is not None:
                expired = now >= _as_aware(info.retry_at)
            else:
                expired = now - _as_aware(info.seen_at) >= UNKNOWN_RESET_HOLD
            if expired:
                self._info = None
                return None
            return info


@dataclass(frozen=True, slots=True)
class StreamError:
    """An error event read from a 200 Responses stream."""

    code: str | None
    message: str | None
    retry_at: datetime | None


def stream_error(event: Any, now: datetime | None = None) -> StreamError | None:
    """The error an SSE event reports (``error`` or ``response.failed``), or None."""
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind == "error":
        nested = event.get("error") if isinstance(event.get("error"), dict) else {}
        source = nested or event
    elif kind == "response.failed":
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        source = response.get("error") if isinstance(response.get("error"), dict) else {}
        if not source:
            return StreamError(code=None, message=None, retry_at=None)
    else:
        return None
    code = source.get("code") or event.get("code")
    message = source.get("message") or event.get("message")
    code = code if isinstance(code, str) and code else None
    message = message if isinstance(message, str) else None
    retry_at = reset_time(payloads=(source, event), now=now)
    return StreamError(code=code or code_from_text(message), message=message, retry_at=retry_at)


class SseErrorScanner:
    """Reads ``data:`` lines of a Responses stream as they pass, reporting errors.

    ``on_error`` gets a :class:`StreamError` for an ``error`` or
    ``response.failed`` event; ``on_completed`` is called for
    ``response.completed``. The bytes themselves are passed on untouched.
    """

    def __init__(
        self,
        on_error: Callable[[StreamError], None],
        on_completed: Callable[[], None],
    ) -> None:
        self._on_error = on_error
        self._on_completed = on_completed
        self._buffer = bytearray()
        self._skipping = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        data = bytes(chunk)
        while data:
            cut = data.find(b"\n")
            if cut < 0:
                if not self._skipping:
                    self._buffer.extend(data)
                    if len(self._buffer) > MAX_LINE_BYTES:
                        self._buffer.clear()
                        self._skipping = True
                return
            if not self._skipping:
                self._buffer.extend(data[:cut])
                self._line(bytes(self._buffer))
            self._buffer.clear()
            self._skipping = False
            data = data[cut + 1 :]

    def close(self) -> None:
        if self._buffer and not self._skipping:
            self._line(bytes(self._buffer))
        self._buffer.clear()

    def _line(self, line: bytes) -> None:
        line = line.rstrip(b"\r")
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if b"response.completed" in payload[:200]:
            if self._type(payload) == "response.completed":
                self._on_completed()
            return
        if b"error" not in payload and b"failed" not in payload:
            return
        try:
            event = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        found = stream_error(event)
        if found is not None:
            self._on_error(found)

    @staticmethod
    def _type(payload: bytes) -> str | None:
        match = re.search(rb'"type"\s*:\s*"([a-z_.]+)"', payload[:200])
        return match.group(1).decode() if match else None
