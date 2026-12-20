"""Validation of a proposal's parts: content per kind, evidence, confidence, fingerprint.

Content shapes (all text is cleaned and length-capped; nothing is trusted):

``memory``
    ``{"memory": str, "topics": [str]}``: one short preference or habit.
``best_practice``
    ``{"body": str, "rules": [str], "example_attachment_ids": [str]}``: a
    rule set; rules are concrete, checkable sentences.
``preference``
    ``{"changes": {field: value}}`` over AnalysisPrefs (validated against
    the current prefs, see preferences.py).
``skill_draft``
    ``{"name": str, "description": str, "steps": [str], "parameters": {},
    "tools": [str]}``: a structured draft Phase 8 completes; it is never
    activated in this phase. ``name`` follows Agno's SKILL.md rule
    (lower-case letters, digits and single hyphens, at most 64).

Evidence is a list of ``{lesson_id, quote}``; lesson ids must exist. The
stored form adds ``important`` per lesson from the lesson row (the model
cannot claim it), the count, and whether any lesson is important.

The fingerprint identifies *what* is proposed (kind, normalised content,
scope), not the wording of the title or rationale, so the same rule
proposed twice is recognised, and a rejected one is remembered.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Attachment, Lesson, LessonAttachment
from app.services.learning import memory_store, preferences
from app.services.lessons.text import clean_text

TITLE_LIMIT: Final = 200
RATIONALE_LIMIT: Final = 2000
QUOTE_LIMIT: Final = 240
BODY_LIMIT: Final = 4000
RULE_LIMIT: Final = 300
MAX_RULES: Final = 12
MAX_EVIDENCE: Final = 30
MAX_EXAMPLES: Final = 6
MAX_STEPS: Final = 20
MAX_SKILL_PARAMS: Final = 20
MAX_SKILL_TOOLS: Final = 12
SKILL_DESCRIPTION_LIMIT: Final = 1024
BEST_PRACTICE_MIN_LESSONS: Final = 3

_SKILL_NAME: Final = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TOOL_NAME: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_PARAM_NAME: Final = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_UUID: Final = re.compile(r"^[0-9a-fA-F-]{8,36}$")
_NORM: Final = re.compile(r"[^a-z0-9]+")
_CONFIDENCE_WORDS: Final[dict[str, str]] = {
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
}


class ProposalValidationError(ValueError):
    """Proposal input that cannot be stored; the message says why."""


class EvidenceRuleError(ProposalValidationError):
    """Too little evidence for the kind (a best practice needs 3 lessons or an important one)."""


def _text(value: Any, limit: int, what: str, *, required: bool = True) -> str:
    cleaned = clean_text(value, limit) if isinstance(value, str) else ""
    if required and not cleaned:
        raise ProposalValidationError(f"{what} is required")
    return cleaned


def _line(value: Any, limit: int, what: str) -> str:
    return _text(value, limit, what).replace("\n", " ")


def clean_title(value: Any) -> str:
    return _line(value, TITLE_LIMIT, "title")


def clean_rationale(value: Any) -> str | None:
    return _text(value, RATIONALE_LIMIT, "rationale", required=False) or None


def clean_confidence(value: Any) -> str | None:
    """'low' | 'medium' | 'high' from a word or a number in 0..1."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ProposalValidationError("confidence must be low, medium or high")
    if isinstance(value, int | float):
        number = float(value)
        if not 0 <= number <= 1:
            raise ProposalValidationError("a numeric confidence must be between 0 and 1")
        return "high" if number >= 0.75 else "medium" if number >= 0.4 else "low"
    word = _CONFIDENCE_WORDS.get(str(value).strip().lower())
    if word is None:
        raise ProposalValidationError("confidence must be low, medium or high")
    return word


def _string_list(value: Any, limit: int, max_items: int, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Iterable) or isinstance(value, Mapping):
        raise ProposalValidationError(f"{what} must be a list of strings")
    out: list[str] = []
    for item in value:
        text = _line(item, limit, what) if isinstance(item, str) and item.strip() else ""
        if text and text not in out:
            out.append(text)
    if len(out) > max_items:
        raise ProposalValidationError(f"at most {max_items} {what}")
    return out


# Content per kind.


def _memory(db: Session, content: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return {
            "memory": memory_store.clean_memory(content.get("memory") or content.get("text")),
            "topics": memory_store.clean_topics(content.get("topics")),
        }
    except memory_store.MemoryValidationError as exc:
        raise ProposalValidationError(str(exc)) from None


def _attachment_ids(db: Session, value: Any) -> list[str]:
    ids = _string_list(value, 36, MAX_EXAMPLES, "example images")
    for attachment_id in ids:
        if not _UUID.match(attachment_id) or db.get(Attachment, attachment_id) is None:
            raise ProposalValidationError(f"example image {attachment_id} does not exist")
    return ids


def _best_practice(db: Session, content: Mapping[str, Any]) -> dict[str, Any]:
    rules = _string_list(content.get("rules"), RULE_LIMIT, MAX_RULES, "rules")
    if not rules:
        raise ProposalValidationError("a best practice needs at least one concrete rule")
    body = _text(content.get("body"), BODY_LIMIT, "body", required=False) or " ".join(rules)
    return {
        "body": body,
        "rules": rules,
        "example_attachment_ids": _attachment_ids(db, content.get("example_attachment_ids")),
    }


def _preference(db: Session, content: Mapping[str, Any]) -> dict[str, Any]:
    changes = content.get("changes")
    try:
        return {"changes": preferences.validate_changes(db, changes)}
    except preferences.PreferenceError as exc:
        raise ProposalValidationError(str(exc)) from None


def _param_value(value: Any) -> Any:
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, str):
        return clean_text(value, 200)
    if isinstance(value, list) and len(value) <= 12:
        return [_param_value(v) for v in value if not isinstance(v, list | dict)]
    raise ProposalValidationError("skill parameters must be numbers, text or short lists")


def _skill_draft(db: Session, content: Mapping[str, Any]) -> dict[str, Any]:
    name = str(content.get("name") or "").strip().lower()
    if not _SKILL_NAME.match(name) or len(name) > 64:
        raise ProposalValidationError(
            "a skill name is lower-case letters, digits and single hyphens (at most 64)"
        )
    steps = _string_list(content.get("steps"), RULE_LIMIT, MAX_STEPS, "steps")
    if not steps:
        raise ProposalValidationError("a skill draft needs at least one step")
    raw_params = content.get("parameters") or {}
    if not isinstance(raw_params, Mapping) or len(raw_params) > MAX_SKILL_PARAMS:
        raise ProposalValidationError(f"parameters must be an object of at most {MAX_SKILL_PARAMS}")
    parameters: dict[str, Any] = {}
    for key, value in raw_params.items():
        if not _PARAM_NAME.match(str(key)):
            raise ProposalValidationError(f"parameter name {key!r} must be snake_case")
        parameters[str(key)] = _param_value(value)
    tools = _string_list(content.get("tools"), 64, MAX_SKILL_TOOLS, "tools")
    for tool in tools:
        if not _TOOL_NAME.match(tool):
            raise ProposalValidationError(f"tool name {tool!r} must be a tool function name")
    return {
        "name": name,
        "description": _text(
            content.get("description"), SKILL_DESCRIPTION_LIMIT, "skill description"
        ),
        "steps": steps,
        "parameters": parameters,
        "tools": tools,
    }


_CONTENT = {
    "memory": _memory,
    "best_practice": _best_practice,
    "preference": _preference,
    "skill_draft": _skill_draft,
}


def clean_content(db: Session, kind: str, content: Any) -> dict[str, Any]:
    """The validated content for ``kind``. Raises ProposalValidationError."""
    cleaner = _CONTENT.get(kind)
    if cleaner is None:
        raise ProposalValidationError(f"unknown proposal kind: {kind}")
    if not isinstance(content, Mapping):
        raise ProposalValidationError("content must be an object")
    return cleaner(db, content)


# Evidence.


def _evidence_items(raw: Any) -> list[tuple[str, Any]]:
    if isinstance(raw, Mapping):
        raw = raw.get("lessons", [])
    if not isinstance(raw, Iterable) or isinstance(raw, str):
        raise ProposalValidationError("evidence must be a list of {lesson_id, quote}")
    items: list[tuple[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            items.append((entry.strip(), None))
        elif isinstance(entry, Mapping):
            items.append((str(entry.get("lesson_id") or "").strip(), entry.get("quote")))
        else:
            raise ProposalValidationError("each evidence item needs a lesson_id")
    return items


def clean_evidence(db: Session, raw: Any) -> dict[str, Any]:
    """{lessons: [{lesson_id, quote, important}], count, important}. Raises on unknown ids."""
    lessons: dict[str, dict[str, Any]] = {}
    for lesson_id, quote in _evidence_items(raw):
        if not lesson_id:
            raise ProposalValidationError("each evidence item needs a lesson_id")
        row = db.get(Lesson, lesson_id) if _UUID.match(lesson_id) else None
        if row is None:
            raise ProposalValidationError(f"lesson {lesson_id} does not exist")
        text = clean_text(quote, QUOTE_LIMIT).replace("\n", " ") if isinstance(quote, str) else ""
        entry = lessons.setdefault(
            lesson_id, {"lesson_id": lesson_id, "quote": None, "important": bool(row.important)}
        )
        if text and not entry["quote"]:
            entry["quote"] = text
    if not lessons:
        raise ProposalValidationError("a proposal needs at least one lesson as evidence")
    if len(lessons) > MAX_EVIDENCE:
        raise ProposalValidationError(f"at most {MAX_EVIDENCE} lessons of evidence")
    items = sorted(lessons.values(), key=lambda e: e["lesson_id"])
    return {
        "lessons": items,
        "count": len(items),
        "important": any(e["important"] for e in items),
    }


def merge_evidence(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """The union of two evidence dicts (the first quote of a lesson wins)."""
    by_id: dict[str, dict[str, Any]] = {}
    for source in (old, new):
        for entry in source.get("lessons") or []:
            current = by_id.setdefault(entry["lesson_id"], dict(entry))
            if not current.get("quote") and entry.get("quote"):
                current["quote"] = entry["quote"]
            current["important"] = bool(current.get("important") or entry.get("important"))
    items = sorted(by_id.values(), key=lambda e: e["lesson_id"])
    merged = {
        "lessons": items,
        "count": len(items),
        "important": any(e["important"] for e in items),
    }
    for key in ("previously_rejected",):
        if key in old:
            merged[key] = old[key]
    return merged


def lesson_ids(evidence: Mapping[str, Any] | None) -> set[str]:
    return {e["lesson_id"] for e in (evidence or {}).get("lessons") or [] if e.get("lesson_id")}


def check_evidence_rule(kind: str, evidence: Mapping[str, Any]) -> None:
    """A best practice needs 3 or more lessons or one marked important."""
    if kind != "best_practice":
        return
    count = int(evidence.get("count") or 0)
    if count >= BEST_PRACTICE_MIN_LESSONS or evidence.get("important"):
        return
    raise EvidenceRuleError(
        f"a best practice needs evidence from at least {BEST_PRACTICE_MIN_LESSONS} lessons or "
        f"from one lesson the user marked important; this has {count} and none is important. "
        "Propose it as a memory instead, or wait for more lessons."
    )


def example_images(db: Session, evidence: Mapping[str, Any], limit: int = 4) -> list[str]:
    """Attachment ids of the evidence lessons' images (oldest first), for examples."""
    ids = sorted(lesson_ids(evidence))
    if not ids:
        return []
    rows = db.scalars(
        select(LessonAttachment.attachment_id)
        .where(LessonAttachment.lesson_id.in_(ids))
        .order_by(LessonAttachment.id)
        .limit(limit)
    )
    return list(dict.fromkeys(rows))


# Fingerprint.


def _norm(text: Any) -> str:
    return _NORM.sub(" ", str(text or "").lower()).strip()


def fingerprint_key(kind: str, content: Mapping[str, Any]) -> str:
    """The part of the content that says *what* is proposed."""
    if kind == "memory":
        return _norm(content.get("memory"))
    if kind == "best_practice":
        return "|".join(sorted(_norm(r) for r in content.get("rules") or []))
    if kind == "preference":
        return json.dumps(content.get("changes") or {}, sort_keys=True, separators=(",", ":"))
    return _norm(content.get("name"))


def fingerprint(kind: str, content: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
    """sha256 hex of kind, the normalised content key and the canonical scope."""
    payload = json.dumps(
        [kind, fingerprint_key(kind, content), {k: scope.get(k) or [] for k in sorted(scope)}],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def content_text(title: str, content: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
    """A canonical text rendering, for the edit distance of an edited proposal."""
    return json.dumps(
        {"title": title, "content": content, "scope": scope}, sort_keys=True, ensure_ascii=False
    )
