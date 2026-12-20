"""Export best practices as Markdown (one document, or one practice).

The text in a best practice is the user's approved wording, but it started
as model output and lesson quotes, so it is treated as untrusted when it is
written into Markdown: characters that would start a heading, a list, a
link, an image, raw HTML or a code fence are escaped, and line breaks are
folded, so an exported file renders as plain text and never as markup the
text smuggled in.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

from sqlalchemy.orm import Session

from app.services.learning import best_practices

_SPECIAL: Final = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~])")
# A quote that is not the user's own words says whose it is.
_QUOTE_SOURCES: Final[dict[str, str]] = {
    "agent_note": "agent note",
    "image_reading": "image reading",
}


def escape(text: Any) -> str:
    """One line of Markdown-safe text (every markup character escaped)."""
    line = " ".join(str(text or "").split())
    return _SPECIAL.sub(r"\\\1", line)


def _scope_line(scope: Mapping[str, Any]) -> str:
    parts = []
    for key, label in (
        ("symbols", "Symbols"),
        ("exchanges", "Exchanges"),
        ("timeframes", "Timeframes"),
        ("task_tags", "Tasks"),
    ):
        values = scope.get(key) or []
        if values:
            parts.append(f"{label}: {', '.join(escape(v) for v in values)}")
    return "; ".join(parts) if parts else "Global"


def practice_markdown(practice: Mapping[str, Any]) -> str:
    """One best practice (the dict of best_practices.to_dict) as a Markdown section."""
    current = practice.get("current") or {}
    lines = [
        f"## {escape(practice.get('title'))} (v{int(practice.get('current_version') or 1)})",
        "",
        f"- Status: {'enabled' if practice.get('enabled') else 'disabled'}",
        f"- Scope: {_scope_line(practice.get('scope') or {})}",
        f"- Updated: {escape(practice.get('updated_at'))}",
        "",
    ]
    body = current.get("body")
    if body:
        lines += [escape(body), ""]
    rules = current.get("rules") or []
    if rules:
        lines += ["Rules:", "", *[f"{i}\\. {escape(r)}" for i, r in enumerate(rules, 1)], ""]
    evidence = current.get("evidence") or {}
    lessons = evidence.get("lessons") or []
    if lessons:
        lines += ["Evidence:", ""]
        for entry in lessons:
            quote = entry.get("quote")
            mark = " (important)" if entry.get("important") else ""
            source = _QUOTE_SOURCES.get(str(entry.get("quote_source") or ""))
            if quote and source:
                quote = f"{quote} ({source})"
            text = f"- Lesson {escape(entry.get('lesson_id'))}{mark}"
            lines.append(f"{text}: {escape(quote)}" if quote else text)
        lines.append("")
    images = current.get("example_attachment_ids") or []
    if images:
        lines += [f"Example images: {', '.join(escape(i) for i in images)}", ""]
    return "\n".join(lines)


def export_markdown(practices: Iterable[Mapping[str, Any]], title: str = "Best practices") -> str:
    sections = [practice_markdown(p) for p in practices]
    header = f"# {escape(title)}\n"
    if not sections:
        return header + "\nNo best practices yet.\n"
    return header + "\n" + "\n".join(sections)


def export_all(db: Session, *, enabled_only: bool = False) -> str:
    """Every best practice (or only enabled ones) as one Markdown document."""
    return export_markdown(best_practices.list_best_practices(db, enabled_only=enabled_only))
