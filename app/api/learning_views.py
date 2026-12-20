"""View models of the Learning page: rows of the learning tables shaped for the templates.

Read only. The page routes (app/api/routes/learning_pages.py) render these
dicts; every write goes through the JSON API and the services in
app/services/learning/. Reads use the ORM models of migration 0009 directly
because the shapes below are presentation (display strings, thumbnails,
diffs), not business rules; content shapes follow
app/services/learning/content.py.

Everything here is data from a model or the user. Nothing is marked safe:
the templates autoescape it, and URLs are built only from ids that passed
:func:`safe_id`, through the authenticated attachment routes.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import (
    Attachment,
    BestPractice,
    BestPracticeVersion,
    Lesson,
    LessonAttachment,
    Proposal,
    ReflectionRun,
)
from app.services.attachments.service import urls as attachment_urls
from app.services.learning import retrieval
from app.services.learning import scope as scope_mod

logger = logging.getLogger(__name__)

KIND_LABELS: Final[dict[str, str]] = {
    "memory": "Memory",
    "best_practice": "Best practice",
    "preference": "Preference change",
    "skill_draft": "Skill draft",
}
# (kind, group heading, help text) in the order the Proposals tab shows them.
KIND_GROUPS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "best_practice",
        "Best practices",
        "Rules seen in 3 or more lessons, or in a lesson you marked important.",
    ),
    ("memory", "Memories", "Short preferences, stored as Agno memories with topics."),
    (
        "preference",
        "Preference changes",
        "Changes to the analysis settings the tools use (pivots, balance zones, stack...).",
    ),
    (
        "skill_draft",
        "Skill drafts",
        "Multi-step procedures. View only until Phase 8 adds replay and activation.",
    ),
)
EDITABLE_KINDS: Final = frozenset({"memory", "best_practice", "preference"})
# Shown next to a quote that is not the user's own words.
QUOTE_LABELS: Final[dict[str, str]] = {
    "agent_note": "agent note",
    "image_reading": "image reading",
}
DECIDED_LIMIT: Final = 30
RUNS_LIMIT: Final = 50
THUMBS_PER_LESSON: Final = 3
EXTRA_JSON_LIMIT: Final = 4000
_SAFE_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# Content keys each kind shows in its own layout; anything else goes under "Other fields".
_SHOWN_KEYS: Final[dict[str, frozenset[str]]] = {
    "memory": frozenset({"memory", "text", "topics"}),
    "best_practice": frozenset({"body", "rules", "example_attachment_ids"}),
    "preference": frozenset({"changes"}),
    "skill_draft": frozenset({"name", "description", "steps", "parameters", "tools"}),
}


# Stored skill steps start with their number ("2. Keep zones ..."); the card
# lists them in an <ol>, which numbers them already.
_STEP_NUMBER: Final = re.compile(r"^\s*\d{1,2}[.)]\s+")


def safe_id(value: Any) -> str | None:
    """The id when it is safe in a URL path segment or a DOM id, else None."""
    text = str(value or "")
    return text if _SAFE_ID.match(text) else None


def iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.isoformat()


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, Iterable) or isinstance(value, Mapping):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item)
        elif isinstance(item, Mapping):
            text = item.get("text") or item.get("rule") or item.get("step")
            if isinstance(text, str) and text.strip():
                out.append(text)
    return out


def scope_view(raw: Any) -> dict[str, Any]:
    scope = scope_mod.stored_scope(raw)
    return {
        **scope,
        "is_global": scope_mod.is_global(scope),
        "label": scope_mod.describe(scope),
        # The edit forms' starting values (comma separated).
        "inputs": {key: ", ".join(scope[key]) for key in scope_mod.SCOPE_KEYS},
    }


def model_label(provider: str | None, slug: str | None) -> str | None:
    if provider and slug:
        return f"{provider}/{slug}"
    return slug or provider or None


# Evidence.


def _lesson_rows(db: Session, user_id: int, ids: set[str]) -> dict[str, Lesson]:
    if not ids:
        return {}
    rows = db.scalars(select(Lesson).where(Lesson.id.in_(ids), Lesson.user_id == user_id))
    return {row.id: row for row in rows}


def _lesson_images(
    db: Session, user_id: int, lesson_ids: set[str], per_lesson: int
) -> dict[str, list[dict[str, Any]]]:
    """Thumbnails of each lesson's images (oldest first), the user's own only."""
    if not lesson_ids:
        return {}
    rows = db.execute(
        select(LessonAttachment.lesson_id, LessonAttachment.caption, Attachment.id, Attachment.mime)
        .join(Attachment, Attachment.id == LessonAttachment.attachment_id)
        .where(LessonAttachment.lesson_id.in_(lesson_ids), Attachment.user_id == user_id)
        .order_by(LessonAttachment.id)
    )
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lesson_id, caption, attachment_id, mime in rows:
        if len(out[lesson_id]) >= per_lesson or safe_id(attachment_id) is None:
            continue
        out[lesson_id].append({**attachment_urls(attachment_id, mime), "caption": caption})
    return out


class EvidenceLoader:
    """Loads the lessons and thumbnails of many evidence blocks in two queries."""

    def __init__(self, db: Session, user_id: int, evidences: Iterable[Any]) -> None:
        ids: set[str] = set()
        for evidence in evidences:
            for entry in _evidence_entries(evidence):
                ids.add(entry["lesson_id"])
        self.lessons = _lesson_rows(db, user_id, ids)
        self.images = _lesson_images(db, user_id, set(self.lessons), THUMBS_PER_LESSON)

    def view(self, raw: Any) -> dict[str, Any]:
        entries = _evidence_entries(raw)
        lessons: list[dict[str, Any]] = []
        for entry in entries:
            row = self.lessons.get(entry["lesson_id"])
            chart = (
                " ".join(p for p in (row.symbol, row.exchange, row.timeframe) if p) if row else ""
            )
            lessons.append(
                {
                    "lesson_id": entry["lesson_id"],
                    "exists": row is not None,
                    "title": row.title if row else None,
                    "quote": entry["quote"],
                    "quote_label": QUOTE_LABELS.get(entry["quote_source"] or ""),
                    "important": bool(entry["important"] or (row is not None and row.important)),
                    "chart": chart,
                    "images": self.images.get(entry["lesson_id"], []) if row else [],
                }
            )
        evidence = raw if isinstance(raw, Mapping) else {}
        count = evidence.get("count")
        observed = evidence.get("observed_on")
        return {
            "lessons": lessons,
            "count": count if isinstance(count, int) and count >= 0 else len(lessons),
            "important": bool(evidence.get("important")) or any(e["important"] for e in lessons),
            "previously_rejected": _previous_decision(evidence.get("previously_rejected")),
            "observed_on": scope_view(observed) if isinstance(observed, Mapping) else None,
        }


def _previous_decision(raw: Any) -> dict[str, Any] | None:
    """The earlier decision a re-proposal overcame, worded for the evidence badge.

    A proposal comes back either after a rejection or after the user removed
    what an approval created; the badge must not say "rejected" for the
    second case.
    """
    if not isinstance(raw, Mapping):
        return None
    status = str(raw.get("status") or "rejected")
    reason = raw.get("reason") if isinstance(raw.get("reason"), str) else None
    if status == "rejected":
        label = "Rejected before; new lessons since"
    else:
        label = "Approved before and later removed; new lessons since"
    return {"status": status, "reason": reason, "label": label}


def _evidence_entries(raw: Any) -> list[dict[str, Any]]:
    items = raw.get("lessons") if isinstance(raw, Mapping) else raw
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        lesson_id = safe_id(item.get("lesson_id"))
        if lesson_id is None:
            continue
        quote = item.get("quote")
        source = item.get("quote_source")
        out.append(
            {
                "lesson_id": lesson_id,
                "quote": quote if isinstance(quote, str) and quote else None,
                "quote_source": source if isinstance(source, str) else None,
                "important": bool(item.get("important")),
            }
        )
    return out


# Proposals.


def _input_value(value: Any) -> str:
    """The text a preference edit field starts with, in the form coerceValue reads back."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list) and all(
        isinstance(v, str | int | float) and not isinstance(v, bool) for v in value
    ):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def pref_type(field: str) -> str:
    """How the edit form reads a preference back: int, float, bool, list or text.

    From the AnalysisPrefs annotation, not from the proposed value: JSON 4.0
    arrives in the browser as the number 4, which would otherwise read as a
    whole-number field and refuse 4.5.
    """
    import types
    import typing

    from app.services.analysis.prefs import AnalysisPrefs

    info = AnalysisPrefs.model_fields.get(field)
    if info is None:
        return "text"
    annotation = info.annotation
    args = (
        [a for a in typing.get_args(annotation) if a is not type(None)]
        if typing.get_origin(annotation) in (typing.Union, types.UnionType)
        else [annotation]
    )
    base = args[0] if args else annotation
    origin = typing.get_origin(base) or base
    if origin is bool:
        return "bool"
    if origin is int:
        return "int"
    if origin is float:
        return "float"
    if origin in (list, tuple):
        inner = typing.get_args(base)
        return "list" if inner and inner[0] in (str, int, float) else "json"
    return "text"


def _preference_changes(
    content: Mapping[str, Any], result_ref: Any, current_prefs: Mapping[str, Any]
) -> list[dict[str, Any]]:
    changes = content.get("changes")
    if not isinstance(changes, Mapping):
        return []
    previous = result_ref.get("previous") if isinstance(result_ref, Mapping) else None
    out = []
    for field, new in changes.items():
        old = (
            previous.get(field)
            if isinstance(previous, Mapping) and field in previous
            else current_prefs.get(str(field))
        )
        out.append(
            {
                "field": str(field),
                "label": str(field).replace("_", " "),
                "old": old,
                "new": new,
                "input_value": _input_value(new),
                "type": pref_type(str(field)),
            }
        )
    return out


def _extra(kind: str, content: Mapping[str, Any]) -> str | None:
    shown = _SHOWN_KEYS.get(kind, frozenset())
    rest = {k: v for k, v in content.items() if k not in shown}
    if kind == "skill_draft":
        for key in ("parameters", "tools"):
            if content.get(key):
                rest[key] = content[key]
    if not rest:
        return None
    text = json.dumps(rest, indent=2, ensure_ascii=False, sort_keys=True, default=str)
    return text[:EXTRA_JSON_LIMIT]


def _display(
    kind: str, content: Mapping[str, Any], result_ref: Any, current_prefs: Mapping[str, Any]
) -> dict[str, Any]:
    display: dict[str, Any] = {"extra": _extra(kind, content)}
    if kind == "memory":
        memory = content.get("memory") or content.get("text") or ""
        display |= {"memory": str(memory), "topics": _str_list(content.get("topics"))}
    elif kind == "best_practice":
        display |= {
            "body": str(content.get("body") or ""),
            "rules": _str_list(content.get("rules")),
        }
    elif kind == "preference":
        display["changes"] = _preference_changes(content, result_ref, current_prefs)
    elif kind == "skill_draft":
        tools = _str_list(content.get("tools"))
        display |= {
            "name": str(content.get("name") or ""),
            "goal": str(content.get("description") or ""),
            "steps": [
                {"text": _STEP_NUMBER.sub("", s), "tool": None, "params": None}
                for s in _str_list(content.get("steps"))
            ],
            "tools": tools,
        }
    return display


def _result_label(kind: str, status: str, result_ref: Any) -> str | None:
    if status not in ("approved", "edited") or not isinstance(result_ref, Mapping):
        return None
    if kind == "best_practice" and result_ref.get("version"):
        return f"Saved as best practice v{result_ref['version']}."
    if kind == "memory":
        return "Saved as a memory."
    if kind == "preference":
        if result_ref.get("undone_at"):
            return "Applied, then undone: the previous analysis settings were restored."
        return "Applied to the analysis settings; the previous values are kept for undo."
    if kind == "skill_draft":
        if result_ref.get("skill_id"):
            return "Turned into a skill draft on the Skills page."
        return "Kept. Turn it into a skill draft to test and approve it."
    return None


def _skill_ref(row: Proposal) -> str | None:
    """The skill a skill_draft proposal was turned into (Phase 8), when it was."""
    ref = row.result_ref if isinstance(row.result_ref, Mapping) else {}
    return safe_id(ref.get("skill_id")) if row.kind == "skill_draft" else None


def proposal_view(
    row: Proposal, evidence: EvidenceLoader, current_prefs: Mapping[str, Any]
) -> dict[str, Any]:
    content = row.content if isinstance(row.content, Mapping) else {}
    return {
        "id": row.id,
        "kind": row.kind,
        "kind_label": KIND_LABELS.get(row.kind, row.kind),
        "title": row.title,
        "status": row.status,
        "content": content,
        "display": _display(row.kind, content, row.result_ref, current_prefs),
        "scope": scope_view(row.scope),
        "evidence": evidence.view(row.evidence),
        "rationale": row.rationale,
        "confidence": row.confidence,
        "model": model_label(row.model_provider, row.model_slug),
        "created_at": iso(row.created_at),
        "decided_at": iso(row.decided_at),
        "decision_reason": row.decision_reason,
        "result_label": _result_label(row.kind, row.status, row.result_ref),
        "editable": row.kind in EDITABLE_KINDS,
        "undoable": _undoable(row),
        "skill_id": _skill_ref(row),
    }


def _undoable(row: Proposal) -> bool:
    """An approved preference change that has not been undone yet."""
    ref = row.result_ref if isinstance(row.result_ref, Mapping) else {}
    return (
        row.kind == "preference"
        and row.status in ("approved", "edited")
        and isinstance(ref.get("previous"), Mapping)
        and not ref.get("undone_at")
    )


def _current_prefs(db: Session) -> dict[str, Any]:
    from app.services.analysis.prefs import get_analysis_prefs

    return get_analysis_prefs(db).model_dump(mode="json")


def proposal_views(db: Session, user_id: int, rows: Sequence[Proposal]) -> list[dict[str, Any]]:
    loader = EvidenceLoader(db, user_id, [r.evidence for r in rows])
    prefs = _current_prefs(db) if any(r.kind == "preference" for r in rows) else {}
    return [proposal_view(r, loader, prefs) for r in rows]


def proposals_tab(db: Session, user_id: int) -> dict[str, Any]:
    pending = list(
        db.scalars(
            select(Proposal)
            .where(Proposal.status == "pending")
            .order_by(Proposal.created_at.desc())
        )
    )
    decided = list(
        db.scalars(
            select(Proposal)
            .where(Proposal.status != "pending")
            .order_by(Proposal.decided_at.desc(), Proposal.created_at.desc())
            .limit(DECIDED_LIMIT)
        )
    )
    views = proposal_views(db, user_id, [*pending, *decided])
    pending_views, decided_views = views[: len(pending)], views[len(pending) :]
    groups = [
        (kind, label, help_text, [p for p in pending_views if p["kind"] == kind])
        for kind, label, help_text in KIND_GROUPS
    ]
    return {"groups": groups, "pending_total": len(pending_views), "decided": decided_views}


def proposal_detail(db: Session, user_id: int, proposal_id: str) -> dict[str, Any] | None:
    row = db.get(Proposal, proposal_id)
    if row is None:
        return None
    return proposal_views(db, user_id, [row])[0]


def pending_count(db: Session) -> int:
    return int(
        db.scalar(select(func.count()).select_from(Proposal).where(Proposal.status == "pending"))
        or 0
    )


# Best practices.


def _example_images(db: Session, user_id: int, ids: Any) -> list[dict[str, Any]]:
    wanted = [i for i in (safe_id(x) for x in _str_list(ids)) if i]
    if not wanted:
        return []
    rows = {
        row.id: row
        for row in db.scalars(
            select(Attachment).where(Attachment.id.in_(wanted), Attachment.user_id == user_id)
        )
    }
    captions = dict(
        db.execute(
            select(LessonAttachment.attachment_id, LessonAttachment.caption).where(
                LessonAttachment.attachment_id.in_(list(rows))
            )
        ).all()
    )
    return [
        {**attachment_urls(i, rows[i].mime), "caption": captions.get(i)}
        for i in wanted
        if i in rows
    ]


def version_text(
    body: str | None, rules: Any, *, title: str | None = None, scope: Any = None
) -> list[str]:
    """The lines a version is compared by: title and scope (when recorded), its
    description, then one line per rule; a scope-only edit shows as a changed
    Scope line."""
    lines: list[str] = []
    if title:
        lines.append(f"Title: {title}")
    if scope is not None:
        lines.append(f"Scope: {scope_mod.describe(scope_mod.stored_scope(scope))}")
    lines.extend(line for line in (body or "").splitlines() if line.strip())
    lines.extend(f"Rule: {rule}" for rule in _str_list(rules))
    return lines


def line_diff(old: Sequence[str], new: Sequence[str]) -> list[tuple[str, str]]:
    """[(op, line)] with op "same", "add" or "del": a plain line diff, oldest first."""
    out: list[tuple[str, str]] = []
    matcher = difflib.SequenceMatcher(a=list(old), b=list(new), autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            out.extend(("same", line) for line in old[i1:i2])
            continue
        out.extend(("del", line) for line in old[i1:i2])
        out.extend(("add", line) for line in new[j1:j2])
    return out


def _versions(db: Session, best_practice_id: str) -> list[BestPracticeVersion]:
    return list(
        db.scalars(
            select(BestPracticeVersion)
            .where(BestPracticeVersion.best_practice_id == best_practice_id)
            .order_by(BestPracticeVersion.version)
        )
    )


def best_practice_view(
    db: Session, user_id: int, row: BestPractice, evidence: EvidenceLoader | None = None
) -> dict[str, Any]:
    versions = _versions(db, row.id)
    current = next((v for v in versions if v.version == row.current_version), None)
    if current is None and versions:
        current = versions[-1]
    loader = evidence or EvidenceLoader(db, user_id, [current.evidence] if current else [])
    return {
        "id": row.id,
        "title": row.title,
        "current_version": row.current_version,
        "enabled": bool(row.enabled),
        "scope": scope_view(row.scope),
        "body": current.body if current else "",
        "rules": _str_list(current.rules) if current else [],
        "examples": _example_images(db, user_id, current.example_attachment_ids if current else []),
        "evidence": loader.view(current.evidence) if current else None,
        "version_count": len(versions),
        # Shortened in the Analyst's context (retrieval caps one item's share).
        "too_large": bool(current)
        and retrieval.too_large(
            row.title, current.body, _str_list(current.rules), scope_mod.stored_scope(row.scope)
        ),
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def best_practices_tab(db: Session, user_id: int) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(BestPractice).order_by(
                BestPractice.enabled.desc(), BestPractice.updated_at.desc()
            )
        )
    )
    return {"best_practices": [best_practice_view(db, user_id, row) for row in rows]}


def best_practice_versions(db: Session, best_practice_id: str) -> list[dict[str, Any]]:
    """Every version, newest first, each with its diff against the one before."""
    out: list[dict[str, Any]] = []
    previous: list[str] | None = None
    for v in _versions(db, best_practice_id):
        lines = version_text(v.body, v.rules, title=v.title, scope=v.scope)
        out.append(
            {
                "version": v.version,
                "created_at": iso(v.created_at),
                "proposal_id": v.created_from_proposal_id,
                "text": "\n".join(lines),
                "diff": line_diff(previous, lines) if previous is not None else [],
            }
        )
        previous = lines
    out.reverse()
    return out


def markdown_filename(title: str) -> str:
    """A safe download name: lower-case ASCII words joined by hyphens."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-")
    return f"best-practice-{slug or 'export'}.md"


# Reflection runs.


def _error_text(error: Any) -> str | None:
    if isinstance(error, Mapping):
        text = error.get("text") or error.get("message") or error.get("code")
        return str(text) if text else "The run failed."
    if isinstance(error, str) and error:
        return error
    return None


def runs_tab(db: Session) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(ReflectionRun).order_by(ReflectionRun.started_at.desc()).limit(RUNS_LIMIT)
        )
    )
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    if rows:
        grouped = db.execute(
            select(Proposal.reflection_run_id, Proposal.status, func.count())
            .where(Proposal.reflection_run_id.in_([r.id for r in rows]))
            .group_by(Proposal.reflection_run_id, Proposal.status)
        )
        for run_id, status, n in grouped:
            counts[run_id][status] = int(n)
    runs = []
    for row in rows:
        c = counts.get(row.id, {})
        lesson_ids = row.lesson_ids if isinstance(row.lesson_ids, list) else []
        runs.append(
            {
                "id": row.id,
                "trigger": row.trigger,
                "status": row.status,
                "summary": row.summary,
                "error": _error_text(row.error),
                "model": model_label(row.model_provider, row.model_slug),
                "lessons": len(lesson_ids),
                "counts": {
                    "total": sum(c.values()),
                    **{k: c.get(k, 0) for k in ("pending", "approved", "edited", "rejected")},
                },
                "started_at": iso(row.started_at),
                "finished_at": iso(row.finished_at),
            }
        )
    return {"runs": runs, "running": any(r["status"] == "running" for r in runs)}


# Memories.


def memory_view(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """A memory dict from memory_store.list_memories, shaped for the template."""
    memory_id = safe_id(item.get("id") or item.get("memory_id"))
    if memory_id is None:
        return None
    return {
        "id": memory_id,
        "dom_id": memory_id,
        "memory": str(item.get("memory") or ""),
        "topics": _str_list(item.get("topics")),
        "scope": scope_view(item.get("scope")),
        "updated_at": iso(item.get("updated_at") or item.get("created_at")),
        "proposal_id": item.get("proposal_id"),
    }
