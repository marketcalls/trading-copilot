"""One-shot flash messages stored in the session.

Used after a POST-redirect-GET so the next page can show "Saved" or an error.
Messages are plain text; templates escape them.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from app.core.sessions import KEY_FLASH

FlashLevel = Literal["info", "success", "warning", "error"]
_MAX_MESSAGES = 5


class FlashMessage(TypedDict):
    level: FlashLevel
    message: str


def flash(session: dict[str, Any], message: str, level: FlashLevel = "info") -> None:
    messages: list[FlashMessage] = list(session.get(KEY_FLASH, []))
    messages.append({"level": level, "message": message})
    # Keep the cookie small even if a loop of redirects keeps adding messages.
    session[KEY_FLASH] = messages[-_MAX_MESSAGES:]


def pop_flashes(session: dict[str, Any]) -> list[FlashMessage]:
    messages = session.pop(KEY_FLASH, [])
    return messages if isinstance(messages, list) else []
