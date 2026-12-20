"""Text helpers of lesson capture: explanations from chat text, default titles.

The user's chat text around a correction is the best evidence of *why* the
agent was wrong, but a chat message also carries requests ("now check the
weekly") that are not explanations. :func:`extract_explanation` keeps the
sentences that give a reason when there are any, and the whole message
otherwise (a short instruction such as "move the upper edge to 22600" is
still what the user wanted). :func:`looks_like_explanation` decides whether
a message sent after a drag is about that correction at all.
"""

from __future__ import annotations

import re
from typing import Any, Final

# Words that introduce a reason. Matched on whole words, case-insensitive.
REASON_CUES: Final[tuple[str, ...]] = (
    "because",
    "since",
    "due to",
    "reason",
    "so that",
    "otherwise",
    "the idea",
    "the point",
    "means",
    "instead",
    "rather than",
    "should",
    "shouldn't",
    "should not",
    "must",
    "always",
    "never",
    "prefer",
    "rule",
)
# Words that tie a message to a correction of a drawing.
CORRECTION_CUES: Final[tuple[str, ...]] = (
    "moved",
    "move",
    "dragged",
    "drag",
    "shifted",
    "adjusted",
    "corrected",
    "fixed",
    "rejected",
    "reject",
    "wrong",
    "incorrect",
    "too high",
    "too low",
    "too wide",
    "too narrow",
    "edge",
    "zone",
    "level",
    "line",
    "trendline",
    "wick",
    "candle",
    "swing",
    "support",
    "resistance",
    "demand",
    "supply",
)

_SENTENCE_SPLIT: Final = re.compile(r"(?<=[.!?])\s+|\n+")
_SPACES: Final = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES: Final = re.compile(r"\n{3,}")
TITLE_LIMIT: Final = 200


def _cue_pattern(cues: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(c).replace(r"\ ", r"\s+") for c in cues)
    return re.compile(rf"(?<![\w'])(?:{alternatives})(?![\w'])", re.IGNORECASE)


_REASON: Final = _cue_pattern(REASON_CUES)
_CORRECTION: Final = _cue_pattern(CORRECTION_CUES)


def clean_text(text: Any, limit: int) -> str:
    """Whitespace-normalised text (paragraphs kept), cut to ``limit`` characters."""
    if not isinstance(text, str):
        return ""
    stripped = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ch.isprintable())
    lines = [_SPACES.sub(" ", line).strip() for line in stripped.split("\n")]
    joined = _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
    if len(joined) <= limit:
        return joined
    return joined[: max(0, limit - 3)].rstrip() + "..."


def has_reason(text: str) -> bool:
    return bool(_REASON.search(text or ""))


def looks_like_explanation(text: str) -> bool:
    """True when a chat message gives a reason or talks about a drawing."""
    return has_reason(text) or bool(_CORRECTION.search(text or ""))


def extract_explanation(text: Any, limit: int = 4000) -> str:
    """The explanation in a chat message: its reasoning sentences, else all of it."""
    cleaned = clean_text(text, limit * 2)
    if not cleaned:
        return ""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(cleaned) if s.strip()]
    reasoned = [s for s in sentences if has_reason(s)]
    chosen = " ".join(reasoned) if reasoned else cleaned
    return clean_text(chosen, limit)


def append_explanation(current: str | None, addition: str, limit: int) -> str | None:
    """``current`` with ``addition`` as a new paragraph, unless it is already there."""
    addition = addition.strip()
    if not addition:
        return current
    if current and addition in current:
        return current
    joined = f"{current}\n\n{addition}" if current else addition
    return clean_text(joined, limit)


def title_from_text(text: Any, limit: int = 80) -> str:
    """A short title from the first sentence of a message (Teach mode fallback)."""
    cleaned = clean_text(text, 1000)
    first = _SENTENCE_SPLIT.split(cleaned, maxsplit=1)[0] if cleaned else ""
    first = first.rstrip(" .!?")
    if not first:
        return "Taught concept"
    if len(first) <= limit:
        return first
    cut = first[:limit].rsplit(" ", 1)[0]
    return (cut or first[:limit]).rstrip(" ,;:") + "..."


def clean_title(title: Any, fallback: str = "Lesson") -> str:
    text = clean_text(title, TITLE_LIMIT).replace("\n", " ") if isinstance(title, str) else ""
    return text or fallback


_KIND_WORDS: Final[dict[str, str]] = {
    "accept": "Accepted",
    "reject": "Rejected",
    "edit": "Corrected",
    "chat_revision": "Revised by chat",
    "note": "Note",
    "image": "Image",
}


def default_title(kind: str, tool: str | None, semantic: str | None, label: str | None) -> str:
    """An automatic title from the first correction, e.g. "Corrected demand zone"."""
    verb = _KIND_WORDS.get(kind, "Lesson")
    what = label or " ".join(x for x in (semantic, _TOOL_NAMES.get(tool or "", tool)) if x)
    return clean_title(f"{verb} {what}".strip() if what else verb)


_TOOL_NAMES: Final[dict[str, str]] = {
    "zone": "zone",
    "trendline": "trend line",
    "ray": "ray",
    "hline": "level",
    "vline": "vertical line",
    "text": "note",
    "swing": "swing marker",
}
