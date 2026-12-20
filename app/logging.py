"""Logging setup with secret redaction and per-request ids.

Every handler gets the redaction filter, so a secret that slips into a log
call (for example an SDK error message that echoes the request payload) is
masked before it reaches the console or the log file.
"""

from __future__ import annotations

import logging
import re
import sys
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

REDACTED = "[REDACTED]"

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# Key names whose values must never be logged. Matching is case-insensitive
# and tolerant of separators, so "apiKey", "api-key" and "API_KEY" all match.
_SENSITIVE_KEYS = (
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|"
    r"password|passwd|secret|ciphertext|encryption[_-]?key|pepper|salt)"
)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer abc / Basic abc (header style or dict repr).
    (
        re.compile(
            r"(?i)(['\"]?authorization['\"]?\s*[:=]\s*['\"]?)([^'\",}\s]+(?:\s+[^'\",}\s]+)?)"
        ),
        r"\1" + REDACTED,
    ),
    # JSON or dict repr: "apikey": "value" / 'apikey': 'value'.
    (
        re.compile(rf"(?i)(['\"][\w-]*{_SENSITIVE_KEYS}['\"]\s*:\s*)(['\"])(.*?)(\2)"),
        r"\1\2" + REDACTED + r"\4",
    ),
    # key=value in query strings, form bodies and plain text.
    (
        re.compile(rf"(?i)(\b[\w-]*{_SENSITIVE_KEYS}\s*=\s*)([^&\s,;'\"]+)"),
        r"\1" + REDACTED,
    ),
    # Sealed secret tokens, in case one is ever logged directly.
    (re.compile(r"\bv[12]:[A-Za-z0-9_-]{1,32}:[A-Za-z0-9_-]{16,}=*"), REDACTED),
)


def redact(text: str) -> str:
    """Mask sensitive values in ``text``."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactionFilter(logging.Filter):
    """Redacts the rendered message and attaches the current request id."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not drop the record
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        return True


class RedactingFormatter(logging.Formatter):
    """Redacts the final output too, which covers tracebacks and exc_text."""

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "request_id"):
            record.request_id = request_id_var.get()
        return redact(super().format(record))


LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s: %(message)s"


def configure_logging(level: str = "INFO", logs_dir: Path | None = None) -> None:
    """Install redacting handlers on the root logger. Safe to call twice."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_copilot", False):
            root.removeHandler(handler)
            handler.close()

    formatter = RedactingFormatter(LOG_FORMAT)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                logs_dir / "copilot.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
        )
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(RedactionFilter())
        handler._copilot = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(level)

    # Uvicorn installs its own handlers unless told otherwise; route its
    # loggers through ours so access logs are redacted as well.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
