"""Compact lesson summaries for the agent's context (Reflection and later phases).

A lesson detail is too large to put in a prompt; :func:`summarize` turns
one into a few plain lines: what was drawn, how the user corrected it (with
the geometric difference in bars, price, percent and ATR), the user's
explanation and the images with the agent's reading. Numbers are copied
from the stored diffs, never recomputed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.lesson import Lesson
from app.services.lessons import service
from app.services.lessons import text as lesson_text

DEFAULT_MAX_CHARS: Final = 900
_VERBS: Final[dict[str, str]] = {
    "accept": "Accepted",
    "reject": "Rejected",
    "edit": "Dragged",
    "chat_revision": "Revised by chat",
}


def _signed(value: Any, digits: int = 2, suffix: str = "") -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return f"{value:+.{digits}f}{suffix}"


def format_row(row: Mapping[str, Any]) -> str:
    """ "point 1: +3 bars, +12.50 (+0.52%, +0.80 ATR)" with the parts that exist."""
    parts: list[str] = []
    bars = row.get("bars")
    if isinstance(bars, (int, float)) and not isinstance(bars, bool) and bars:
        parts.append(f"{int(bars):+d} bars")
    price = _signed(row.get("price"))
    extras = [x for x in (_signed(row.get("pct"), 2, "%"), _signed(row.get("atr"), 2, " ATR")) if x]
    if price is not None:
        parts.append(f"{price} ({', '.join(extras)})" if extras else price)
    return f"point {row.get('point')}: {', '.join(parts) if parts else 'unchanged'}"


def _drawing_name(drawing: Mapping[str, Any] | None) -> str:
    if not drawing:
        return "drawing"
    return str(
        drawing.get("label")
        or " ".join(str(x) for x in (drawing.get("semantic"), drawing.get("tool")) if x)
        or "drawing"
    )


def summarize(detail: Mapping[str, Any], max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """A few plain lines describing one lesson (``service.lesson_detail`` output)."""
    chart = (detail.get("symbol"), detail.get("exchange"), detail.get("timeframe"))
    flags = [
        " ".join(str(x) for x in chart if x),
        "teach" if detail.get("teach") else "",
        "important" if detail.get("important") else "",
        str(detail.get("status") or ""),
    ]
    lines = [f'Lesson "{detail.get("title")}" ({"; ".join(f for f in flags if f)})']
    net = {n["annotation_id"]: n for n in detail.get("net_diffs") or []}
    seen_net: set[str] = set()
    for item in detail.get("items") or []:
        kind = item.get("kind")
        if kind in _VERBS:
            line = f"- {_VERBS[kind]} {_drawing_name(item.get('drawing'))}"
            if kind == "reject" and item.get("reason"):
                line += f": {item['reason']}"
            if kind == "chat_revision" and item.get("reason"):
                line += f' ("{item["reason"]}")'
            lines.append(line)
            annotation_id = item.get("annotation_id")
            first_edit = annotation_id in net and annotation_id not in seen_net
            if kind in service.EDIT_KINDS and first_edit:
                seen_net.add(annotation_id)
                rows = "; ".join(format_row(r) for r in net[annotation_id]["rows"])
                lines.append(f"  net change: {rows}")
        elif kind == "note":
            after = item.get("after") if isinstance(item.get("after"), Mapping) else {}
            lines.append(f"- Note: {after.get('text') or item.get('reason') or ''}")
    if detail.get("explanation"):
        lines.append(f"Explanation: {detail['explanation']}")
    for image in detail.get("attachments") or []:
        reading = image.get("reading") or {}
        marks = len(reading.get("markings") or [])
        caption = image.get("caption") or "no caption"
        lines.append(f"Image: {caption}; agent read {marks} marking(s)")
    return lesson_text.clean_text("\n".join(lines), max_chars)


def lesson_summaries(
    db: Session,
    user_id: int,
    *,
    symbol: str | None = None,
    exchange: str | None = None,
    limit: int = 5,
    max_chars: int = DEFAULT_MAX_CHARS,
    include_archived: bool = False,
) -> list[str]:
    """Summaries of the user's newest lessons, important ones first."""
    stmt = select(Lesson).where(Lesson.user_id == user_id)
    if symbol:
        stmt = stmt.where(Lesson.symbol == symbol.strip().upper())
    if exchange:
        stmt = stmt.where(Lesson.exchange == exchange.strip().upper())
    if not include_archived:
        stmt = stmt.where(Lesson.status != "archived")
    rows = db.scalars(
        stmt.order_by(Lesson.important.desc(), Lesson.updated_at.desc()).limit(max(1, limit))
    ).all()
    return [summarize(service.lesson_detail(db, row), max_chars) for row in rows]
