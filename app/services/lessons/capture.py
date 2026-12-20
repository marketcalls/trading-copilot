"""Automatic lesson capture: corrections, chat text, images and Teach mode notes.

Entry points (each commits its own writes and returns what it touched, so
the caller can tell the browser with a ``lesson`` SSE event):

* :func:`on_annotation_event`: called by AnnotationService after an accept,
  reject or edit of an agent drawing was committed (a drag from the chart,
  or a chat revision through the ``revise_annotation`` tool);
* :func:`record_note`: the ``record_lesson_note`` tool (Teach mode concepts
  and anything the agent was explicitly taught);
* :func:`on_turn_complete`: called by the chat runner when a turn ends; it
  links the turn's user message (as the explanation), its images and the
  agent's reading of each to the lesson they belong to.

Grouping rules, in order (only ``open`` lessons are ever extended):

1. same chat turn: a lesson that already holds the turn's user message;
2. same annotation: a lesson with an item on the same annotation, last
   updated within ``window_seconds`` (``lesson_capture`` settings);
3. same agent answer: a lesson about drawings proposed by the same agent
   message, within the window (``group_by_agent_message``);
4. otherwise a new lesson.

The user's chat text "around" a correction is its explanation: a message
sent in the drawing's chat within ``explanation_window_seconds`` before the
correction (when it reads like an explanation), or the next message after
it (linked when the turn ends). Every hook is idempotent: an event already
captured, a message already linked or an image already attached is not
added twice.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import literal_column, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Annotation, AnnotationEvent, ChatMessage, ChatSession
from app.db.models.attachment import Attachment, ImageReading
from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.services.lessons import text as lesson_text
from app.services.lessons.settings import LessonCaptureSettings, load_capture_settings

logger = logging.getLogger(__name__)

# Annotation event kinds that are corrections, and the lesson item kind of each.
EVENT_ITEM_KINDS: Final[dict[str, str]] = {
    "accepted": "accept",
    "rejected": "reject",
    "edited": "edit",
}
CORRECTION_KINDS: Final[frozenset[str]] = frozenset({"accept", "reject", "edit", "chat_revision"})
MAX_NOTE_CHARS: Final = 4000
MAX_SNAPSHOT_ANNOTATIONS: Final = 200
# How far back the "same chat turn" lookup scans (a turn never lasts longer).
TURN_LOOKBACK: Final = timedelta(days=1)
RECENT_LESSONS: Final = 100


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """A lesson a hook created or extended."""

    lesson_id: str
    title: str
    created: bool

    def event(self) -> dict[str, Any]:
        """The ``lesson`` SSE payload."""
        return {
            "lesson_id": self.lesson_id,
            "title": self.title,
            "action": "created" if self.created else "updated",
        }


# Lookups.


def teach_mode(session: ChatSession | None) -> bool:
    return bool(getattr(session, "teach_mode", False)) if session is not None else False


def turn_user_message(db: Session, assistant: ChatMessage) -> ChatMessage | None:
    """The user message that started the turn of ``assistant``."""
    return db.scalar(
        select(ChatMessage)
        .where(
            ChatMessage.session_id == assistant.session_id,
            ChatMessage.role == "user",
            ChatMessage.seq < assistant.seq,
        )
        .order_by(ChatMessage.seq.desc())
        .limit(1)
    )


def agent_message_for(db: Session, annotation: Annotation) -> ChatMessage | None:
    """The assistant answer that proposed ``annotation`` (its source run id)."""
    source = annotation.source if isinstance(annotation.source, dict) else {}
    run_id = source.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    return db.scalar(
        select(ChatMessage)
        .where(ChatMessage.run_id == run_id, ChatMessage.role == "assistant")
        .limit(1)
    )


def _recent_open(db: Session, user_id: int, since: datetime) -> list[Lesson]:
    return list(
        db.scalars(
            select(Lesson)
            .where(Lesson.user_id == user_id, Lesson.status == "open", Lesson.updated_at >= since)
            .order_by(Lesson.updated_at.desc())
            .limit(RECENT_LESSONS)
        )
    )


def _message_ids(lesson: Lesson) -> list[str]:
    raw = lesson.user_message_ids
    return [str(x) for x in raw] if isinstance(raw, list) else []


def lessons_with_message(db: Session, user_id: int, message_id: str, now: datetime) -> list[Lesson]:
    """Open lessons that already hold ``message_id`` (the same chat turn), newest first."""
    return [
        lesson
        for lesson in _recent_open(db, user_id, now - TURN_LOOKBACK)
        if message_id in _message_ids(lesson)
    ]


def _linked_anywhere(db: Session, user_id: int, message_id: str, since: datetime) -> bool:
    """True when any lesson (whatever its status) holds ``message_id``."""
    rows = db.scalars(
        select(Lesson).where(Lesson.user_id == user_id, Lesson.updated_at >= since).limit(500)
    )
    return any(message_id in _message_ids(lesson) for lesson in rows)


def _lesson_for_annotation(
    db: Session, user_id: int, annotation_id: str, since: datetime
) -> Lesson | None:
    return db.scalar(
        select(Lesson)
        .join(LessonItem, LessonItem.lesson_id == Lesson.id)
        .where(
            Lesson.user_id == user_id,
            Lesson.status == "open",
            Lesson.updated_at >= since,
            LessonItem.annotation_id == annotation_id,
        )
        .order_by(Lesson.updated_at.desc())
        .limit(1)
    )


def _lesson_for_agent_message(
    db: Session, user_id: int, agent_message_id: str, since: datetime
) -> Lesson | None:
    return db.scalar(
        select(Lesson)
        .where(
            Lesson.user_id == user_id,
            Lesson.status == "open",
            Lesson.updated_at >= since,
            Lesson.agent_message_id == agent_message_id,
        )
        .order_by(Lesson.updated_at.desc())
        .limit(1)
    )


def _items(db: Session, lesson_id: str) -> list[LessonItem]:
    return list(
        db.scalars(
            select(LessonItem).where(LessonItem.lesson_id == lesson_id).order_by(LessonItem.id)
        )
    )


# Writes.


def chart_snapshot(
    db: Session,
    user_id: int,
    symbol: str | None,
    exchange: str | None,
    agent_message: ChatMessage | None,
) -> tuple[dict[str, Any] | None, int | None]:
    """The chart state now (timeframe, layout, range, drawings) and its version.

    The version the agent saw when it answered is kept inside the snapshot
    (``agent_saw_version``), so a reviewer can tell whether the chart moved
    between the proposal and the correction.
    """
    agent_version = agent_message.chart_state_version if agent_message is not None else None
    if not symbol or not exchange:
        return None, agent_version
    from app.services.chart import chart_state_service
    from app.services.chart.errors import ChartError

    try:
        state = chart_state_service.get_state(db, user_id, symbol, exchange)
    except ChartError:
        return None, agent_version
    rows = db.scalars(
        select(Annotation)
        .where(
            Annotation.user_id == user_id,
            Annotation.symbol == state["symbol"],
            Annotation.exchange == state["exchange"],
            Annotation.deleted_at.is_(None),
        )
        .order_by(Annotation.created_at, Annotation.id)
        .limit(MAX_SNAPSHOT_ANNOTATIONS)
    )
    snapshot = {
        "symbol": state["symbol"],
        "exchange": state["exchange"],
        "timeframe": state["timeframe"],
        "layout": state["layout"],
        "visible_range": state["visible_range"],
        "version": state["version"],
        "agent_saw_version": agent_version,
        "annotations": [
            {
                "id": row.id,
                "tool": row.tool,
                "semantic": row.semantic,
                "author": row.author,
                "status": row.status,
                "timeframe": row.timeframe,
                "label": row.label,
                "points": [dict(p) for p in row.points or []],
                "version": row.version,
            }
            for row in rows
        ],
    }
    return snapshot, int(state["version"])


def _new_lesson(
    db: Session,
    *,
    user_id: int,
    title: str,
    teach: bool,
    session_id: str | None,
    symbol: str | None,
    exchange: str | None,
    timeframe: str | None,
    agent_message: ChatMessage | None,
    now: datetime,
) -> Lesson:
    snapshot, version = chart_snapshot(db, user_id, symbol, exchange, agent_message)
    lesson = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        session_id=session_id,
        title=lesson_text.clean_title(title),
        status="open",
        important=False,
        teach=teach,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        chart_state=snapshot,
        chart_state_version=version,
        agent_message_id=agent_message.id if agent_message is not None else None,
        user_message_ids=[],
        explanation=None,
        created_at=now,
        updated_at=now,
    )
    db.add(lesson)
    db.flush()
    return lesson


def link_user_message(
    lesson: Lesson, message: ChatMessage, settings: LessonCaptureSettings
) -> bool:
    """Add ``message`` to the lesson and its text to the explanation; False if already there."""
    ids = _message_ids(lesson)
    if message.id in ids:
        return False
    # A new list: JSON columns do not notice in-place changes.
    lesson.user_message_ids = [*ids, message.id]
    explanation = lesson_text.extract_explanation(message.content, settings.max_explanation_chars)
    lesson.explanation = lesson_text.append_explanation(
        lesson.explanation, explanation, settings.max_explanation_chars
    )
    return True


def latest_reading(db: Session, attachment_id: str) -> ImageReading | None:
    return db.scalar(
        select(ImageReading)
        .where(ImageReading.attachment_id == attachment_id)
        .order_by(ImageReading.id.desc())
        .limit(1)
    )


def link_attachments(db: Session, lesson: Lesson, message: ChatMessage, now: datetime) -> int:
    """Attach the images of ``message`` to the lesson (with an ``image`` item each).

    Returns how many were newly attached. The agent's reading is linked here
    when it exists already and refreshed by :func:`refresh_readings` later.
    """
    attachments = db.scalars(
        select(Attachment)
        .where(Attachment.message_id == message.id, Attachment.user_id == lesson.user_id)
        # Upload order, as the chat shows them: created_at ties under a coarse
        # clock, so SQLite's rowid (insertion order) breaks them, never the uuid.
        .order_by(Attachment.created_at, literal_column("attachments.rowid"))
    ).all()
    if not attachments:
        return 0
    have = set(
        db.scalars(
            select(LessonAttachment.attachment_id).where(LessonAttachment.lesson_id == lesson.id)
        )
    )
    added = 0
    for attachment in attachments:
        if attachment.id in have:
            continue
        reading = latest_reading(db, attachment.id)
        db.add(
            LessonAttachment(
                lesson_id=lesson.id,
                attachment_id=attachment.id,
                caption=attachment.caption,
                agent_reading_id=reading.id if reading is not None else None,
                created_at=now,
            )
        )
        db.add(
            LessonItem(
                lesson_id=lesson.id,
                kind="image",
                message_id=message.id,
                after={"attachment_id": attachment.id, "caption": attachment.caption},
                created_at=now,
            )
        )
        added += 1
    return added


def refresh_readings(db: Session, lesson: Lesson) -> bool:
    """Point each lesson image at the agent's newest reading of it."""
    changed = False
    for link in db.scalars(select(LessonAttachment).where(LessonAttachment.lesson_id == lesson.id)):
        reading = latest_reading(db, link.attachment_id)
        if reading is not None and link.agent_reading_id != reading.id:
            link.agent_reading_id = reading.id
            changed = True
    return changed


def _touch(lesson: Lesson, now: datetime) -> None:
    lesson.updated_at = now


def _user_messages_before(
    db: Session,
    session_id: str,
    *,
    after_seq: int | None,
    since: datetime,
    until: datetime,
) -> list[ChatMessage]:
    stmt = select(ChatMessage).where(
        ChatMessage.session_id == session_id,
        ChatMessage.role == "user",
        ChatMessage.created_at >= since,
        ChatMessage.created_at <= until,
    )
    if after_seq is not None:
        stmt = stmt.where(ChatMessage.seq > after_seq)
    return list(db.scalars(stmt.order_by(ChatMessage.seq)))


# Hooks.


def on_annotation_event(
    db: Session,
    annotation: Annotation,
    event: AnnotationEvent,
    *,
    via_chat: bool = False,
    turn_message_id: str | None = None,
) -> CaptureResult | None:
    """Capture one committed review event of an agent drawing into a lesson.

    ``via_chat`` marks an edit the agent applied on the user's chat
    instruction (``revise_annotation``); ``turn_message_id`` is the user
    message of that turn, which groups every correction of the turn and is
    linked as the explanation. Commits; returns None when nothing is
    captured (a human drawing, an event kind that is not a correction, an
    accept while ``capture_accepts`` is off).
    """
    kind = EVENT_ITEM_KINDS.get(event.kind)
    if kind is None or annotation.author != "agent":
        return None
    if kind == "edit" and via_chat:
        kind = "chat_revision"
    settings = load_capture_settings(db)
    if kind == "accept" and not settings.capture_accepts:
        return None
    user_id = annotation.user_id
    existing = db.scalar(select(LessonItem).where(LessonItem.event_id == event.id).limit(1))
    if existing is not None:
        lesson = db.get(Lesson, existing.lesson_id)
        return CaptureResult(lesson.id, lesson.title, False) if lesson is not None else None
    now = event.created_at or utcnow()
    window_start = now - timedelta(seconds=settings.window_seconds)
    agent_message = agent_message_for(db, annotation)
    turn_message = db.get(ChatMessage, turn_message_id) if turn_message_id else None

    lesson: Lesson | None = None
    if turn_message is not None:
        found = lessons_with_message(db, user_id, turn_message.id, now)
        lesson = found[0] if found else None
    if lesson is None:
        lesson = _lesson_for_annotation(db, user_id, annotation.id, window_start)
    if lesson is None and settings.group_by_agent_message and agent_message is not None:
        lesson = _lesson_for_agent_message(db, user_id, agent_message.id, window_start)
    created = lesson is None
    session_id = (
        turn_message.session_id
        if turn_message is not None
        else agent_message.session_id
        if agent_message is not None
        else None
    )
    if lesson is None:
        session = db.get(ChatSession, session_id) if session_id else None
        lesson = _new_lesson(
            db,
            user_id=user_id,
            title=lesson_text.default_title(
                kind, annotation.tool, annotation.semantic, annotation.label
            ),
            teach=teach_mode(session),
            session_id=session_id,
            symbol=annotation.symbol,
            exchange=annotation.exchange,
            timeframe=annotation.timeframe,
            agent_message=agent_message,
            now=now,
        )
    db.add(
        LessonItem(
            lesson_id=lesson.id,
            kind=kind,
            annotation_id=annotation.id,
            event_id=event.id,
            message_id=turn_message.id if turn_message is not None else None,
            before=event.before,
            after=event.after,
            diff=event.diff,
            reason=event.reason,
            created_at=now,
        )
    )
    if kind == "reject" and event.reason:
        lesson.explanation = lesson_text.append_explanation(
            lesson.explanation, event.reason, settings.max_explanation_chars
        )
    if turn_message is not None:
        link_user_message(lesson, turn_message, settings)
        link_attachments(db, lesson, turn_message, now)
    elif session_id is not None:
        _explanation_before(db, lesson, session_id, agent_message, now, settings)
    _touch(lesson, now)
    db.commit()
    return CaptureResult(lesson.id, lesson.title, created)


def _explanation_before(
    db: Session,
    lesson: Lesson,
    session_id: str,
    agent_message: ChatMessage | None,
    now: datetime,
    settings: LessonCaptureSettings,
) -> None:
    """Link user messages sent shortly before a correction that explain it.

    Only messages after the answer that proposed the drawing count (the
    question that led to the proposal is not an explanation), and only ones
    no lesson holds yet.
    """
    since = now - timedelta(seconds=settings.explanation_window_seconds)
    candidates = _user_messages_before(
        db,
        session_id,
        after_seq=agent_message.seq if agent_message is not None else None,
        since=since,
        until=now,
    )
    for message in candidates:
        if not lesson_text.looks_like_explanation(message.content):
            continue
        if _linked_anywhere(db, lesson.user_id, message.id, since - TURN_LOOKBACK):
            continue
        link_user_message(lesson, message, settings)
        link_attachments(db, lesson, message, now)


def record_note(
    db: Session,
    *,
    user_id: int,
    assistant_message_id: str,
    title: str,
    text: str,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
) -> CaptureResult:
    """A ``note`` item (what the user taught) in the lesson of its concept.

    In Teach mode each concept is one lesson, found by its title within the
    chat; outside Teach mode the note joins the lesson of the current turn
    (a correction just captured) or starts one. The turn's user message
    and its images are linked as well. Commits.
    """
    assistant = db.get(ChatMessage, assistant_message_id)
    if assistant is None:
        raise LookupError("the chat message of this turn was not found")
    session = db.get(ChatSession, assistant.session_id)
    if session is None or session.user_id != user_id:
        raise LookupError("the chat of this turn was not found")
    settings = load_capture_settings(db)
    teach = teach_mode(session)
    now = utcnow()
    clean_title = lesson_text.clean_title(title, fallback="")
    note = lesson_text.clean_text(text, MAX_NOTE_CHARS)
    if not clean_title or not note:
        raise ValueError("a lesson note needs a title and a text")
    user_message = turn_user_message(db, assistant)

    in_turn = lessons_with_message(db, user_id, user_message.id, now) if user_message else []
    window = settings.teach_window_seconds if teach else settings.window_seconds
    lesson = _same_title(in_turn, clean_title) or _same_title(
        _session_lessons(db, user_id, session.id, now - timedelta(seconds=window)), clean_title
    )
    if lesson is None and not teach and in_turn:
        lesson = in_turn[0]
    created = lesson is None
    if lesson is None:
        lesson = _new_lesson(
            db,
            user_id=user_id,
            title=clean_title,
            teach=teach,
            session_id=session.id,
            symbol=symbol or session.symbol,
            exchange=exchange or session.exchange,
            timeframe=timeframe or assistant.chart_timeframe,
            agent_message=assistant,
            now=now,
        )
    db.add(
        LessonItem(
            lesson_id=lesson.id,
            kind="note",
            message_id=assistant.id,
            after={"title": clean_title, "text": note},
            reason=note,
            created_at=now,
        )
    )
    if user_message is not None:
        link_user_message(lesson, user_message, settings)
        link_attachments(db, lesson, user_message, now)
    _touch(lesson, now)
    db.commit()
    return CaptureResult(lesson.id, lesson.title, created)


def _same_title(lessons: Iterable[Lesson], title: str) -> Lesson | None:
    wanted = title.casefold()
    return next((lesson for lesson in lessons if lesson.title.casefold() == wanted), None)


def _session_lessons(db: Session, user_id: int, session_id: str, since: datetime) -> list[Lesson]:
    recent = _recent_open(db, user_id, since)
    return [lesson for lesson in recent if lesson.session_id == session_id]


def on_turn_complete(db: Session, assistant_message_id: str) -> list[CaptureResult]:
    """Link a finished turn's user message, images and readings to lessons.

    * lessons the turn already touched (a chat revision, a note) get the
      turn's images and the agent's newest reading of each;
    * otherwise the message explains the latest unexplained correction in
      this chat, when it was sent within the explanation window and reads
      like an explanation (or carries images);
    * in Teach mode an unlinked message extends the chat's latest taught
      concept within the teach window, or starts a new one.

    Commits; returns the lessons touched.
    """
    assistant = db.get(ChatMessage, assistant_message_id)
    if assistant is None or assistant.role != "assistant":
        return []
    session = db.get(ChatSession, assistant.session_id)
    message = turn_user_message(db, assistant)
    if session is None or message is None:
        return []
    settings = load_capture_settings(db)
    user_id = session.user_id
    now = utcnow()
    has_images = (
        db.scalar(select(Attachment.id).where(Attachment.message_id == message.id).limit(1))
        is not None
    )
    touched: dict[str, CaptureResult] = {}
    lessons = lessons_with_message(db, user_id, message.id, now)
    if not lessons and not _linked_anywhere(db, user_id, message.id, now - TURN_LOOKBACK):
        target = _explanation_target(db, user_id, session.id, message, settings)
        if target is not None and (
            has_images or lesson_text.looks_like_explanation(message.content)
        ):
            link_user_message(target, message, settings)
            lessons = [target]
            touched[target.id] = CaptureResult(target.id, target.title, False)
        elif teach_mode(session):
            lesson, created = _teach_lesson(db, user_id, session, assistant, message, now, settings)
            link_user_message(lesson, message, settings)
            lessons = [lesson]
            touched[lesson.id] = CaptureResult(lesson.id, lesson.title, created)
    for lesson in lessons:
        added = link_attachments(db, lesson, message, now)
        db.flush()
        refreshed = refresh_readings(db, lesson)
        if added or refreshed or lesson.id in touched:
            _touch(lesson, now)
            touched.setdefault(lesson.id, CaptureResult(lesson.id, lesson.title, False))
    db.commit()
    return list(touched.values())


def _explanation_target(
    db: Session,
    user_id: int,
    session_id: str,
    message: ChatMessage,
    settings: LessonCaptureSettings,
) -> Lesson | None:
    """The latest correction lesson of this chat still waiting for an explanation.

    A lesson qualifies when its newest correction came within the
    explanation window before ``message`` and after every user message it
    already holds (a correction that was explained already is not
    explained again by an unrelated later message).
    """
    since = message.created_at - timedelta(seconds=settings.explanation_window_seconds)
    for lesson in _recent_open(db, user_id, since):
        if lesson.session_id != session_id:
            continue
        corrections = [i for i in _items(db, lesson.id) if i.kind in CORRECTION_KINDS]
        if not corrections:
            continue
        last = max(i.created_at for i in corrections)
        if not since <= last <= message.created_at + timedelta(seconds=1):
            continue
        linked_times = _message_times(db, _message_ids(lesson))
        if linked_times and max(linked_times) >= last:
            continue
        return lesson
    return None


def _message_times(db: Session, ids: Sequence[str]) -> list[datetime]:
    if not ids:
        return []
    return list(db.scalars(select(ChatMessage.created_at).where(ChatMessage.id.in_(list(ids)))))


def _teach_lesson(
    db: Session,
    user_id: int,
    session: ChatSession,
    assistant: ChatMessage,
    message: ChatMessage,
    now: datetime,
    settings: LessonCaptureSettings,
) -> tuple[Lesson, bool]:
    """The chat's current taught concept, or a new one titled from the message."""
    since = now - timedelta(seconds=settings.teach_window_seconds)
    for lesson in _session_lessons(db, user_id, session.id, since):
        if lesson.teach:
            return lesson, False
    lesson = _new_lesson(
        db,
        user_id=user_id,
        title=lesson_text.title_from_text(message.content),
        teach=True,
        session_id=session.id,
        symbol=message.chart_symbol or session.symbol,
        exchange=message.chart_exchange or session.exchange,
        timeframe=message.chart_timeframe,
        agent_message=assistant,
        now=now,
    )
    return lesson, True
