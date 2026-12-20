"""Reading and editing lessons: list, detail with items, images and diffs, update, delete.

Every function is scoped to the owning user: a lesson id from a URL is only
honoured when it belongs to the caller (a foreign id is "not found", never
"forbidden", so ids cannot be probed).

The detail view carries the geometry in two forms: each item's own event
diff (``diff_rows``: bars, price, percent and ATR per anchor), and per
annotation the net difference between the agent's original drawing and the
final version after every edit (``net_diffs``), which is what Reflection
and skill replay compare against.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import ChatMessage
from app.db.models.attachment import Attachment, ImageReading
from app.db.models.lesson import LESSON_STATUSES, Lesson, LessonAttachment, LessonItem
from app.services.lessons import text as lesson_text

MAX_TITLE: Final = 200
MAX_EXPLANATION: Final = 8000
MAX_LIST: Final = 200
PREVIEW_CHARS: Final = 160
EXCERPT_CHARS: Final = 600
EDIT_KINDS: Final[frozenset[str]] = frozenset({"edit", "chat_revision"})
UPDATABLE: Final[frozenset[str]] = frozenset({"title", "explanation", "important", "status"})


class LessonNotFoundError(LookupError):
    """No lesson with that id belongs to the user."""


class LessonValidationError(ValueError):
    """An update with a bad field."""


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _row(db: Session, user_id: int, lesson_id: Any) -> Lesson:
    if not isinstance(lesson_id, str) or not lesson_id or len(lesson_id) > 64:
        raise LessonNotFoundError("lesson not found")
    row = db.get(Lesson, lesson_id)
    if row is None or row.user_id != user_id:
        raise LessonNotFoundError("lesson not found")
    return row


# URLs of the authenticated attachment routes (never a file path).


def attachment_urls(attachment_id: str, mime: str | None = None) -> dict[str, str]:
    """``url`` (full-size view), ``original_url`` and ``thumb_url`` of an image.

    A HEIC original is not shown full size (browsers cannot decode it): its
    ``url`` is the LLM copy, re-encoded as JPEG or PNG.
    """
    from app.services.attachments.service import urls

    found = urls(attachment_id, mime)
    return {k: found[k] for k in ("url", "original_url", "thumb_url")}


# Diffs.


def diff_rows(diff: Any) -> list[dict[str, Any]]:
    """One row per anchor of an event diff: bars, price, percent, ATR multiples."""
    if not isinstance(diff, Mapping):
        return []
    rows: list[dict[str, Any]] = []
    for index, point in enumerate(diff.get("points") or []):
        if not isinstance(point, Mapping):
            continue
        rows.append(
            {
                "point": index + 1,
                "bars": point.get("delta_time_bars"),
                "price": point.get("delta_price"),
                "pct": point.get("delta_price_pct"),
                "atr": point.get("delta_atr"),
            }
        )
    return rows


def _points(snapshot: Any) -> list[Mapping[str, Any]]:
    if not isinstance(snapshot, Mapping):
        return []
    return [p for p in snapshot.get("points") or [] if isinstance(p, Mapping)]


def _sum_or_none(values: Sequence[Any]) -> float | None:
    if not values or any(not isinstance(v, (int, float)) or isinstance(v, bool) for v in values):
        return None
    return round(float(sum(values)), 6)


def net_diffs(items: Sequence[LessonItem]) -> list[dict[str, Any]]:
    """Per annotation: the agent's first geometry against the final one.

    Prices and percent come straight from the first ``before`` and the last
    ``after`` points; bars and ATR multiples add up the per-edit diffs (a
    bar count needs the bars in between, which only the edit had loaded).
    """
    by_annotation: dict[str, list[LessonItem]] = {}
    for item in items:
        if item.kind in EDIT_KINDS and item.annotation_id:
            by_annotation.setdefault(item.annotation_id, []).append(item)
    out: list[dict[str, Any]] = []
    for annotation_id, edits in by_annotation.items():
        first, last = _points(edits[0].before), _points(edits[-1].after)
        if not first or len(first) != len(last):
            continue
        rows: list[dict[str, Any]] = []
        for index, (old, new) in enumerate(zip(first, last, strict=True)):
            per_edit = [
                (e.diff or {}).get("points", [])[index]
                for e in edits
                if isinstance(e.diff, Mapping) and len((e.diff or {}).get("points", [])) > index
            ]
            old_price, new_price = old.get("price"), new.get("price")
            delta = (
                round(float(new_price) - float(old_price), 10)
                if isinstance(old_price, (int, float)) and isinstance(new_price, (int, float))
                else None
            )
            rows.append(
                {
                    "point": index + 1,
                    "bars": _sum_or_none([p.get("delta_time_bars") for p in per_edit]),
                    "price": delta,
                    "pct": round(delta / float(old_price) * 100, 6)
                    if delta is not None and old_price
                    else None,
                    "atr": _sum_or_none([p.get("delta_atr") for p in per_edit]),
                }
            )
        snapshot = edits[0].before if isinstance(edits[0].before, Mapping) else {}
        out.append(
            {
                "annotation_id": annotation_id,
                "tool": snapshot.get("tool"),
                "semantic": snapshot.get("semantic"),
                "label": snapshot.get("label"),
                "timeframe": snapshot.get("timeframe"),
                "edits": len(edits),
                "rows": rows,
            }
        )
    return out


# Serialisation.


def _item_dict(item: LessonItem) -> dict[str, Any]:
    snapshot = item.after if isinstance(item.after, Mapping) else item.before
    drawing = None
    if isinstance(snapshot, Mapping) and snapshot.get("tool"):
        drawing = {
            "tool": snapshot.get("tool"),
            "semantic": snapshot.get("semantic"),
            "label": snapshot.get("label"),
            "timeframe": snapshot.get("timeframe"),
        }
    return {
        "id": item.id,
        "kind": item.kind,
        "annotation_id": item.annotation_id,
        "event_id": item.event_id,
        "message_id": item.message_id,
        "drawing": drawing,
        "before": item.before,
        "after": item.after,
        "diff": item.diff,
        "diff_rows": diff_rows(item.diff),
        "reason": item.reason,
        "created_at": _iso(item.created_at),
    }


def _reading_dict(reading: ImageReading | None) -> dict[str, Any] | None:
    if reading is None:
        return None
    markings = reading.markings if isinstance(reading.markings, list) else []
    return {
        "id": reading.id,
        "message_id": reading.message_id,
        "markings": markings,
        "summary": reading.summary,
        "model": reading.model,
        "created_at": _iso(reading.created_at),
    }


def _attachments(db: Session, lesson: Lesson) -> list[dict[str, Any]]:
    links = db.scalars(
        select(LessonAttachment)
        .where(LessonAttachment.lesson_id == lesson.id)
        .order_by(LessonAttachment.id)
    ).all()
    out: list[dict[str, Any]] = []
    for link in links:
        attachment = db.get(Attachment, link.attachment_id)
        if attachment is None or attachment.user_id != lesson.user_id:
            continue
        reading = db.get(ImageReading, link.agent_reading_id) if link.agent_reading_id else None
        if reading is None:
            # The reading may have been recorded after the link was made.
            reading = db.scalar(
                select(ImageReading)
                .where(ImageReading.attachment_id == attachment.id)
                .order_by(ImageReading.id.desc())
                .limit(1)
            )
        out.append(
            {
                "attachment_id": attachment.id,
                "caption": link.caption if link.caption is not None else attachment.caption,
                **attachment_urls(attachment.id, attachment.mime),
                "width": attachment.width,
                "height": attachment.height,
                "mime": attachment.mime,
                "symbol": attachment.symbol,
                "exchange": attachment.exchange,
                "timeframe": attachment.timeframe,
                "range_from": attachment.range_from,
                "range_to": attachment.range_to,
                "message_id": attachment.message_id,
                "reading": _reading_dict(reading),
            }
        )
    return out


def _agent_message(db: Session, lesson: Lesson) -> dict[str, Any] | None:
    if not lesson.agent_message_id:
        return None
    row = db.get(ChatMessage, lesson.agent_message_id)
    if row is None:
        return None
    return {
        "id": row.id,
        "session_id": row.session_id,
        "model": {"provider": row.model_provider, "slug": row.model_slug}
        if row.model_slug
        else None,
        "excerpt": lesson_text.clean_text(row.content, EXCERPT_CHARS),
        "annotations": (row.annotations or {}).get("created", [])
        if isinstance(row.annotations, Mapping)
        else [],
        "chart_state_version": row.chart_state_version,
        "created_at": _iso(row.created_at),
    }


def _user_messages(db: Session, lesson: Lesson) -> list[dict[str, Any]]:
    ids = [str(x) for x in lesson.user_message_ids or [] if isinstance(x, str)]
    if not ids:
        return []
    rows = {
        row.id: row
        for row in db.scalars(select(ChatMessage).where(ChatMessage.id.in_(ids)))
        if row.role == "user"
    }
    return [
        {
            "id": rows[i].id,
            "session_id": rows[i].session_id,
            "text": rows[i].content,
            "created_at": _iso(rows[i].created_at),
        }
        for i in ids
        if i in rows
    ]


def _base_dict(lesson: Lesson) -> dict[str, Any]:
    return {
        "id": lesson.id,
        "title": lesson.title,
        "status": lesson.status,
        "important": bool(lesson.important),
        "teach": bool(lesson.teach),
        "symbol": lesson.symbol,
        "exchange": lesson.exchange,
        "timeframe": lesson.timeframe,
        "session_id": lesson.session_id,
        "agent_message_id": lesson.agent_message_id,
        "explanation": lesson.explanation,
        "created_at": _iso(lesson.created_at),
        "updated_at": _iso(lesson.updated_at),
    }


def lesson_detail(db: Session, lesson: Lesson) -> dict[str, Any]:
    items = db.scalars(
        select(LessonItem).where(LessonItem.lesson_id == lesson.id).order_by(LessonItem.id)
    ).all()
    return {
        **_base_dict(lesson),
        "chart_state": lesson.chart_state,
        "chart_state_version": lesson.chart_state_version,
        "user_message_ids": list(lesson.user_message_ids or []),
        "agent_message": _agent_message(db, lesson),
        "user_messages": _user_messages(db, lesson),
        "items": [_item_dict(i) for i in items],
        "counts": dict(Counter(i.kind for i in items)),
        "net_diffs": net_diffs(items),
        "attachments": _attachments(db, lesson),
    }


# Public API.


def list_lessons(
    db: Session,
    user_id: int,
    *,
    status: str | None = None,
    important: bool | None = None,
    teach: bool | None = None,
    symbol: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Lessons newest first with item counts; ``total`` counts the filtered set."""
    if status is not None and status not in LESSON_STATUSES:
        raise LessonValidationError(f"status must be one of {', '.join(LESSON_STATUSES)}")
    conditions = [Lesson.user_id == user_id]
    if status is not None:
        conditions.append(Lesson.status == status)
    if important is not None:
        conditions.append(Lesson.important.is_(important))
    if teach is not None:
        conditions.append(Lesson.teach.is_(teach))
    if symbol:
        conditions.append(Lesson.symbol == symbol.strip().upper())
    total = db.scalar(select(func.count()).select_from(Lesson).where(*conditions)) or 0
    rows = db.scalars(
        select(Lesson)
        .where(*conditions)
        .order_by(Lesson.updated_at.desc(), Lesson.id)
        .limit(max(1, min(limit, MAX_LIST)))
        .offset(max(0, offset))
    ).all()
    ids = [r.id for r in rows]
    counts: dict[str, Counter[str]] = {i: Counter() for i in ids}
    if ids:
        for lesson_id, kind, n in db.execute(
            select(LessonItem.lesson_id, LessonItem.kind, func.count())
            .where(LessonItem.lesson_id.in_(ids))
            .group_by(LessonItem.lesson_id, LessonItem.kind)
        ):
            counts[lesson_id][kind] = n
        images = dict(
            db.execute(  # type: ignore[arg-type]
                select(LessonAttachment.lesson_id, func.count())
                .where(LessonAttachment.lesson_id.in_(ids))
                .group_by(LessonAttachment.lesson_id)
            ).all()
        )
    else:
        images = {}
    lessons = [
        {
            **_base_dict(r),
            "explanation_preview": lesson_text.clean_text(r.explanation or "", PREVIEW_CHARS),
            "counts": dict(counts[r.id]),
            "image_count": int(images.get(r.id, 0)),
        }
        for r in rows
    ]
    return {"lessons": lessons, "total": int(total)}


def get_lesson(db: Session, user_id: int, lesson_id: Any) -> dict[str, Any]:
    return lesson_detail(db, _row(db, user_id, lesson_id))


def _clean_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(changes) - UPDATABLE)
    if unknown:
        raise LessonValidationError(f"unknown field(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    if "title" in changes:
        title = changes["title"]
        if not isinstance(title, str) or not lesson_text.clean_title(title, fallback=""):
            raise LessonValidationError("title must be a non-empty string")
        if len(title) > MAX_TITLE * 2:
            raise LessonValidationError(f"title is longer than {MAX_TITLE} characters")
        out["title"] = lesson_text.clean_title(title)
    if "explanation" in changes:
        value = changes["explanation"]
        if value is not None and not isinstance(value, str):
            raise LessonValidationError("explanation must be a string or null")
        if isinstance(value, str) and len(value) > MAX_EXPLANATION:
            raise LessonValidationError(f"explanation is longer than {MAX_EXPLANATION} characters")
        out["explanation"] = lesson_text.clean_text(value, MAX_EXPLANATION) or None
    if "important" in changes:
        if not isinstance(changes["important"], bool):
            raise LessonValidationError("important must be true or false")
        out["important"] = changes["important"]
    if "status" in changes:
        if changes["status"] not in LESSON_STATUSES:
            raise LessonValidationError(f"status must be one of {', '.join(LESSON_STATUSES)}")
        out["status"] = changes["status"]
    return out


def update_lesson(
    db: Session, user_id: int, lesson_id: Any, changes: Mapping[str, Any]
) -> dict[str, Any]:
    """Change title, explanation, important or status; returns the detail."""
    if not isinstance(changes, Mapping):
        raise LessonValidationError("body must be an object")
    row = _row(db, user_id, lesson_id)
    clean = _clean_changes(changes)
    for key, value in clean.items():
        setattr(row, key, value)
    if clean:
        row.updated_at = utcnow()
        db.commit()
    return lesson_detail(db, row)


def mark_important(
    db: Session, user_id: int, lesson_id: Any, important: bool = True
) -> dict[str, Any]:
    return update_lesson(db, user_id, lesson_id, {"important": important})


def delete_lesson(db: Session, user_id: int, lesson_id: Any) -> None:
    """Delete a lesson with its items and image links.

    The images themselves stay: they belong to the chat messages they were
    sent with. An image attached directly to this lesson is unlinked.
    """
    row = _row(db, user_id, lesson_id)
    for attachment in db.scalars(select(Attachment).where(Attachment.lesson_id == row.id)):
        attachment.lesson_id = None
    # Children first with plain DELETEs: the ORM has no relationship to
    # order them, and SQLite enforces the foreign keys.
    db.execute(delete(LessonItem).where(LessonItem.lesson_id == row.id))
    db.execute(delete(LessonAttachment).where(LessonAttachment.lesson_id == row.id))
    db.delete(row)
    db.commit()


def lessons_for_messages(
    db: Session, user_id: int, message_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """Lessons per chat message, for the chat transcript: ``{message_id: [{lesson_id, title}]}``.

    An assistant message lists the lessons it proposed drawings for or
    wrote notes into; a user message lists the lessons it explains.
    """
    wanted = set(message_ids)
    if not wanted:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}

    def add(message_id: str, lesson: Lesson) -> None:
        entries = out.setdefault(message_id, [])
        if all(e["lesson_id"] != lesson.id for e in entries):
            entries.append({"lesson_id": lesson.id, "title": lesson.title})

    lessons = db.scalars(
        select(Lesson).where(Lesson.user_id == user_id).order_by(Lesson.created_at)
    ).all()
    by_id = {lesson.id: lesson for lesson in lessons}
    for lesson in lessons:
        if lesson.agent_message_id in wanted:
            add(str(lesson.agent_message_id), lesson)
        for message_id in lesson.user_message_ids or []:
            if message_id in wanted:
                add(str(message_id), lesson)
    if by_id:
        rows = db.execute(
            select(LessonItem.message_id, LessonItem.lesson_id).where(
                LessonItem.message_id.in_(list(wanted)), LessonItem.lesson_id.in_(list(by_id))
            )
        ).all()
        for message_id, lesson_id in rows:
            add(str(message_id), by_id[lesson_id])
    return out
