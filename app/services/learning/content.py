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

Evidence is a list of ``{lesson_id, quote, quote_source}``; lesson ids must
exist. ``quote_source`` says who wrote the quoted words (``user``,
``agent_note`` for the Analyst's own notes and revision reasons,
``image_reading``), so the Learning page never shows model text as the
user's. A quote is never filled in for the model: a lesson cited without a
quote stores ``quote: null``. The stored form adds ``important`` per lesson
from the lesson row (the model cannot claim it), the count, and whether any
lesson is important.

The fingerprint identifies *what* is proposed (kind, normalised content,
scope), not the wording of the title or rationale, so the same rule
proposed twice is recognised, and a rejected one is remembered. A
preference change is global (analysis_prefs has no per-chart values), so
its fingerprint has no scope. :func:`similar` catches what an exact
fingerprint misses: a reworded memory, a best practice with mostly the same
rules, a change to the same preference fields.
"""

from __future__ import annotations

import difflib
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
_NUMBER: Final = re.compile(r"\d+(?:\.\d+)?")
QUOTE_SOURCES: Final[tuple[str, ...]] = ("user", "agent_note", "image_reading")
# How alike two texts must be to count as the same proposal (difflib ratio).
SIMILAR_RATIO: Final = 0.85
# Share of rules two best practices must have in common to count as the same.
SIMILAR_RULES: Final = 0.5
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


def _evidence_items(raw: Any) -> list[tuple[str, Any, Any]]:
    if isinstance(raw, Mapping):
        raw = raw.get("lessons", [])
    if not isinstance(raw, Iterable) or isinstance(raw, str):
        raise ProposalValidationError("evidence must be a list of {lesson_id, quote}")
    items: list[tuple[str, Any, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            items.append((entry.strip(), None, None))
        elif isinstance(entry, Mapping):
            items.append(
                (
                    str(entry.get("lesson_id") or "").strip(),
                    entry.get("quote"),
                    entry.get("quote_source"),
                )
            )
        else:
            raise ProposalValidationError("each evidence item needs a lesson_id")
    return items


def clean_evidence(db: Session, raw: Any) -> dict[str, Any]:
    """{lessons: [{lesson_id, quote, quote_source, important}], count, important}.

    Raises on unknown ids. ``quote_source`` is kept only from the known
    vocabulary (the Reflection tools set it from where the quote matched).
    """
    lessons: dict[str, dict[str, Any]] = {}
    for lesson_id, quote, source in _evidence_items(raw):
        if not lesson_id:
            raise ProposalValidationError("each evidence item needs a lesson_id")
        row = db.get(Lesson, lesson_id) if _UUID.match(lesson_id) else None
        if row is None:
            raise ProposalValidationError(f"lesson {lesson_id} does not exist")
        text = clean_text(quote, QUOTE_LIMIT).replace("\n", " ") if isinstance(quote, str) else ""
        entry = lessons.setdefault(
            lesson_id,
            {
                "lesson_id": lesson_id,
                "quote": None,
                "quote_source": None,
                "important": bool(row.important),
            },
        )
        if text and not entry["quote"]:
            entry["quote"] = text
            entry["quote_source"] = source if source in QUOTE_SOURCES else None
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
                current["quote_source"] = entry.get("quote_source")
            current["important"] = bool(current.get("important") or entry.get("important"))
    items = sorted(by_id.values(), key=lambda e: e["lesson_id"])
    merged = {
        "lessons": items,
        "count": len(items),
        "important": any(e["important"] for e in items),
    }
    for key in ("previously_rejected", "observed_on"):
        if key in old:
            merged[key] = old[key]
    return merged


def quoted_lesson_ids(evidence: Mapping[str, Any] | None) -> set[str]:
    """Lessons of ``evidence`` cited with a quote (checked against the lesson's text)."""
    return {
        e["lesson_id"]
        for e in (evidence or {}).get("lessons") or []
        if e.get("lesson_id") and e.get("quote")
    }


def lesson_ids(evidence: Mapping[str, Any] | None) -> set[str]:
    return {e["lesson_id"] for e in (evidence or {}).get("lessons") or [] if e.get("lesson_id")}


def meets_best_practice_rule(count: int, important: bool) -> bool:
    return count >= BEST_PRACTICE_MIN_LESSONS or important


def check_evidence_rule(kind: str, evidence: Mapping[str, Any]) -> None:
    """A best practice needs 3 or more lessons or one marked important."""
    if kind != "best_practice":
        return
    count = int(evidence.get("count") or 0)
    if meets_best_practice_rule(count, bool(evidence.get("important"))):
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
    """sha256 hex of kind, the normalised content key and the canonical scope.

    A preference change leaves the scope out: preferences are global, so
    the same change under another scope is the same proposal.
    """
    scope_part = {} if kind == "preference" else {k: scope.get(k) or [] for k in sorted(scope)}
    payload = json.dumps(
        [kind, fingerprint_key(kind, content), scope_part],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


def _same_numbers(a: str, b: str) -> bool:
    """'20/50 EMA' and '9/21 EMA' read alike but are different rules."""
    return sorted(_NUMBER.findall(a)) == sorted(_NUMBER.findall(b))


def _text_alike(a: str, b: str) -> bool:
    return a == b or (_same_numbers(a, b) and _ratio(a, b) >= SIMILAR_RATIO)


def _rules_alike(a: list[str], b: list[str]) -> bool:
    """Whether two rule sets share at least half their rules (each matched once)."""
    if not a or not b:
        return False
    unused = list(b)
    shared = 0
    for rule in a:
        match = next((other for other in unused if _text_alike(rule, other)), None)
        if match is not None:
            unused.remove(match)
            shared += 1
    return shared / max(len(a), len(b)) >= SIMILAR_RULES


def similar(
    kind: str,
    content: Mapping[str, Any],
    scope: Mapping[str, Any],
    other_content: Mapping[str, Any],
    other_scope: Mapping[str, Any],
) -> bool:
    """Whether two proposals of ``kind`` propose the same thing in other words.

    * preference: the same changed field names (whatever the scope, the
      values may differ: the user said no to changing those settings);
    * memory: the normalised texts are alike (difflib ratio >= 0.85 with the
      same numbers);
    * best practice: half or more of the rules are alike, or the whole rule
      text is;
    * skill draft: alike names, or alike steps.

    Apart from preferences, the scopes must overlap (scope.scopes_overlap).
    """
    from app.services.learning.scope import scopes_overlap

    if kind == "preference":
        mine = (content.get("changes") or {}).keys()
        theirs = (other_content.get("changes") or {}).keys()
        return bool(mine) and set(mine) == set(theirs)
    if not scopes_overlap(scope, other_scope):
        return False
    if kind == "best_practice":
        mine_rules = [_norm(r) for r in content.get("rules") or []]
        their_rules = [_norm(r) for r in other_content.get("rules") or []]
        return _rules_alike(mine_rules, their_rules) or _text_alike(
            fingerprint_key(kind, content), fingerprint_key(kind, other_content)
        )
    if kind == "skill_draft":
        steps = "|".join(_norm(x) for x in content.get("steps") or [])
        other_steps = "|".join(_norm(x) for x in other_content.get("steps") or [])
        return _text_alike(_norm(content.get("name")), _norm(other_content.get("name"))) or (
            bool(steps) and _text_alike(steps, other_steps)
        )
    return _text_alike(fingerprint_key(kind, content), fingerprint_key(kind, other_content))


def content_text(title: str, content: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
    """A canonical text rendering, for the edit distance of an edited proposal."""
    return json.dumps(
        {"title": title, "content": content, "scope": scope}, sort_keys=True, ensure_ascii=False
    )
