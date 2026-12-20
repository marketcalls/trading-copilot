"""Lessons: what the user taught the Analyst, kept as evidence for later phases.

A lesson is the Capture step of the learning loop. It is evidence, not a
rule: Phase 7 (Reflection) reads lessons to propose memories and best
practices, and Phase 8 (Skills) replays them, but nothing in a lesson
changes the agent's behaviour until the user approves something built from
it. The schema therefore keeps raw facts apart from interpretation:

``lessons``
    The context the correction happened in (symbol, exchange, timeframe, the
    chart state snapshot and its version), what the agent did
    (``agent_message_id``), the user messages around the correction
    (``user_message_ids``) and the user's explanation in their own words.
    ``teach`` marks a lesson captured in Teach mode (one per taught concept);
    ``status`` is the review state ('open', 'reviewed', 'archived') and
    ``important`` a user flag Reflection may weigh.

``lesson_items``
    One row per thing that happened: an accept, a reject (with its reason),
    a drag edit, a chat revision (``reason`` holds the instruction text), a
    note, or an image. ``before``, ``after`` and ``diff`` are copied from
    the annotation event (``event_id``), so the geometric difference between
    the agent's drawing and the final version survives even if the
    annotation is later deleted.

``lesson_attachments``
    The images of a lesson with their captions and the agent's reading of
    each (``agent_reading_id`` points at ``image_readings``).

``lessons.chart_state`` (snapshot schema 2), written once when the lesson
is created and extended when a later item concerns another drawing::

    {
      "schema": 2,
      "symbol", "exchange",
      "timeframe": the lesson's timeframe (what the drawings are shown on),
      "chart_timeframe": the chart's active timeframe at capture,
      "layout", "visible_range", "version": the chart state at capture,
      "agent_saw_version": the chart version the agent's answer was built on,
      "as_of": ISO time of the agent's answer (its data ends there),
      "indicators": [{id, name, params, scope_timeframe, author}] pinned,
      "annotations": [{id, tool, semantic, author, status, timeframe,
                       visible_on, label, points, version, as_reviewed?}]
    }

``annotations`` holds the newest live drawings shown on the lesson's
timeframe (at most 200, oldest first; rejected proposals left out). Every
drawing an item is about is always present, rebuilt from its event's
``before`` (``as_reviewed: true``), so a replay shows what the agent
proposed rather than the corrected geometry; the correction itself is in
the items' ``before``, ``after`` and ``diff``.

Time fields: ``created_at`` is when capture started the lesson and
``updated_at`` the last change of any kind (capture or a user edit).
Capture groups new evidence by *evidence time* (the newest item, the newest
linked user message, or the creation; see
``app.services.lessons.capture.evidence_time``), never by ``updated_at``, so
editing an old lesson on the Lessons page does not reopen its grouping
window. Phase 7 should read evidence time the same way.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0008.
LESSON_STATUSES: tuple[str, ...] = ("open", "reviewed", "archived")
LESSON_ITEM_KINDS: tuple[str, ...] = ("accept", "reject", "edit", "chat_revision", "note", "image")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Lesson(Base):
    """One captured lesson: context, what the agent did, what the user corrected."""

    __tablename__ = "lessons"
    __table_args__ = (
        CheckConstraint(_in_list("status", LESSON_STATUSES), name="status"),
        Index("ix_lessons_user_updated", "user_id", "updated_at"),
        Index("ix_lessons_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    # The chat the lesson was captured in (grouping corrections of one chat).
    session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    important: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    teach: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The normalized chart state when the lesson was captured, and its version.
    chart_state: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    chart_state_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agent_message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    # [message id, ...] of the user's messages around the correction.
    user_message_ids: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"Lesson(id={self.id!r}, title={self.title!r}, status={self.status!r})"


class LessonItem(Base):
    """One correction or note within a lesson, with the geometry it changed."""

    __tablename__ = "lesson_items"
    __table_args__ = (
        CheckConstraint(_in_list("kind", LESSON_ITEM_KINDS), name="kind"),
        Index("ix_lesson_items_lesson", "lesson_id", "id"),
        Index("ix_lesson_items_annotation", "annotation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lesson_id: Mapped[str] = mapped_column(String(36), ForeignKey("lessons.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    annotation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("annotations.id", ondelete="SET NULL"), nullable=True
    )
    event_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("annotation_events.id", ondelete="SET NULL"), nullable=True
    )
    # The chat message the item came from (a note, a chat revision).
    message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    before: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    after: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    diff: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # Reject reason, chat instruction text or note text.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"LessonItem(lesson_id={self.lesson_id!r}, kind={self.kind!r})"


class LessonAttachment(Base):
    """An image of a lesson, with its caption and the agent's reading of it."""

    __tablename__ = "lesson_attachments"
    __table_args__ = (
        UniqueConstraint("lesson_id", "attachment_id", name="uq_lesson_attachments_lesson_image"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lesson_id: Mapped[str] = mapped_column(String(36), ForeignKey("lessons.id", ondelete="CASCADE"))
    attachment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("attachments.id", ondelete="CASCADE")
    )
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent_reading_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("image_readings.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return (
            f"LessonAttachment(lesson_id={self.lesson_id!r}, attachment_id={self.attachment_id!r})"
        )
