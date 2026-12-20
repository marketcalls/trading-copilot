"""Parse the structured brief back into facts, interpretation and confidence.

Facts and interpretation are stored apart for traceability: each fact keeps
the tool result ids it cites, and ``verified`` says whether every cited id
is a successful data result of the same message (an id from an earlier
answer, or a draw or render result that only echoes the model's input,
leaves the fact unverified). A fact with no citation, or
one citing an unknown id, stays visible but unverified, so a reviewer can
spot a number the model did not get from a tool.

Parsing is tolerant: a reply without the headings (a clarifying question)
yields no facts and the whole text as content.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Final

from app.agents.instructions import (
    APPLIED_HEADING,
    DRAWINGS_HEADING,
    FACTS_HEADING,
    INTERPRETATION_HEADING,
    NOTE_HEADING,
)

_HEADING: Final = re.compile(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*\s*$")
_BOLD_HEADING: Final = re.compile(r"^\s{0,3}\*\*(.+?)\*\*\s*:?\s*$")
_BULLET: Final = re.compile(r"^\s{0,6}(?:[-*+]|\d+[.)])\s+(.*)$")
_CITATION: Final = re.compile(r"\btr_(\d{1,6})\b")
# One vocabulary with the browser's chip (app/static/js/chat/render.js
# CONFIDENCE_RE): a line starting with "Confidence" (optionally "level"),
# then one of these words; moderate maps to medium, "very high" and
# "very low" to high and low. The done event carries the parsed value and
# the chip shows it, so the stored and the shown confidence always agree.
_CONFIDENCE: Final = re.compile(
    r"(?im)^[^\w\n]*confidence(?:[ \t]+level)?[^\w\n]*"
    r"(very[ \t]+high|very[ \t]+low|high|medium|moderate|low)\b"
)
_NONE: Final = re.compile(r"^\W*(none|n/?a|nothing)\W*$", re.IGNORECASE)

_SECTIONS: Final[dict[str, str]] = {
    FACTS_HEADING.lower(): "facts",
    INTERPRETATION_HEADING.lower(): "interpretation",
    DRAWINGS_HEADING.lower(): "drawings",
    "drawings": "drawings",
    APPLIED_HEADING.lower(): "applied",
    "applied memories, best practices and skills": "applied",
    NOTE_HEADING.lower(): "note",
}
MAX_FACTS: Final = 50
MAX_FACT_CHARS: Final = 500


@dataclass(slots=True)
class Brief:
    facts: list[dict[str, Any]] = field(default_factory=list)
    interpretation: str | None = None
    confidence: str | None = None
    applied: list[str] = field(default_factory=list)
    structured: bool = False


def _section_of(line: str) -> str | None:
    match = _HEADING.match(line) or _BOLD_HEADING.match(line)
    if match is None:
        return None
    name = match.group(1).strip().rstrip(":").strip().lower()
    return _SECTIONS.get(name)


def _split(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        section = _section_of(line)
        if section is not None:
            current = section
            sections.setdefault(section, [])
            continue
        if current is not None:
            sections[current].append(line)
    return sections


def _items(lines: list[str]) -> list[str]:
    items: list[str] = []
    for line in lines:
        match = _BULLET.match(line)
        if match:
            items.append(match.group(1).strip())
        elif line.strip() and items:
            items[-1] = f"{items[-1]} {line.strip()}"  # a wrapped bullet
        elif line.strip():
            items.append(line.strip())
    return [i for i in items if i and not _NONE.match(i)]


def normalise_confidence(word: str) -> str | None:
    """'high' | 'medium' | 'low' for a stated level (moderate is medium)."""
    level = " ".join(word.lower().split())
    if "high" in level:
        return "high"
    if "low" in level:
        return "low"
    if level in ("medium", "moderate"):
        return "medium"
    return None


def cited_ids(text: str) -> list[str]:
    return list(dict.fromkeys(f"tr_{n}" for n in _CITATION.findall(text)))


def parse_brief(text: str, known_ids: Collection[str]) -> Brief:
    """Split ``text`` into the brief's parts; ``known_ids`` are the successful result ids."""
    sections = _split(text or "")
    if "facts" not in sections and "interpretation" not in sections:
        return Brief()
    facts = []
    for item in _items(sections.get("facts", []))[:MAX_FACTS]:
        ids = cited_ids(item)
        facts.append(
            {
                "text": item[:MAX_FACT_CHARS],
                "result_ids": ids,
                "verified": bool(ids) and all(i in known_ids for i in ids),
            }
        )
    interpretation_lines = sections.get("interpretation", [])
    joined = "\n".join(interpretation_lines).strip()
    match = _CONFIDENCE.search(joined)
    confidence = normalise_confidence(match.group(1)) if match else None
    interpretation = _CONFIDENCE.sub("", joined).strip() or None
    return Brief(
        facts=facts,
        interpretation=interpretation,
        confidence=confidence,
        applied=_items(sections.get("applied", [])),
        structured=True,
    )
