"""Chart annotations (agent drawings) and their audit trail.

An annotation is one drawing on the chart in normalized form: the tool, the
semantic meaning, who drew it, where it stands in the review flow and its
anchors in time and price. ``id`` is a uuid4 string and is also the drawing
id on the chart, so the server and the browser never have to map ids.

Every change goes through app/services/chart/annotation_service.py, which
writes one ``annotation_events`` row per change with the geometry before and
after; Phase 6 builds lessons from those rows.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0004; the service validates against these lists.
ANNOTATION_TOOLS: tuple[str, ...] = ("zone", "trendline", "ray", "hline", "vline", "text", "swing")
ANNOTATION_AUTHORS: tuple[str, ...] = ("human", "agent")
ANNOTATION_STATUSES: tuple[str, ...] = ("proposed", "accepted", "rejected", "edited")
EVENT_KINDS: tuple[str, ...] = ("proposed", "accepted", "rejected", "edited", "deleted", "restored")
PRICE_SOURCES: tuple[str, ...] = ("tool", "snapped", "human", "estimated_image")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Annotation(Base):
    """One drawing. ``points`` is ``[{time, price, price_source}]`` (UTC seconds).

    ``visible_on`` lists the timeframe codes the drawing shows on (null means
    every timeframe). ``source`` records where an agent proposal came from
    (model, run_id, evidence). ``version`` increases on every change and is
    the optimistic-concurrency token clients send back. ``deleted_at`` marks
    a soft delete: the row and its events stay for the audit trail.
    """

    __tablename__ = "annotations"
    __table_args__ = (
        CheckConstraint(_in_list("tool", ANNOTATION_TOOLS), name="tool"),
        CheckConstraint(_in_list("author", ANNOTATION_AUTHORS), name="author"),
        CheckConstraint(_in_list("status", ANNOTATION_STATUSES), name="status"),
        CheckConstraint("version > 0", name="version_positive"),
        Index("ix_annotations_series", "user_id", "symbol", "exchange", "timeframe"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(16))
    timeframe: Mapped[str] = mapped_column(String(16))
    tool: Mapped[str] = mapped_column(String(16))
    semantic: Mapped[str] = mapped_column(String(32))
    author: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16))
    points: Mapped[Any] = mapped_column(JSON)
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    visible_on: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    source: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    # SQLAlchemy then writes every UPDATE as "... WHERE version = <old>" and
    # bumps it, so two writers that read the same version cannot both win.
    __mapper_args__: ClassVar[dict[str, Any]] = {"version_id_col": version}

    def __repr__(self) -> str:
        return f"Annotation(id={self.id!r}, tool={self.tool!r}, status={self.status!r})"


class AnnotationEvent(Base):
    """One change to an annotation: who did what, and the geometry before and after.

    ``diff`` holds the per-point deltas of an edit (bars, price, percent and
    ATR multiples); it is null for events that do not move the drawing.
    """

    __tablename__ = "annotation_events"
    __table_args__ = (
        CheckConstraint(_in_list("kind", EVENT_KINDS), name="kind"),
        CheckConstraint(_in_list("actor", ANNOTATION_AUTHORS), name="actor"),
        Index("ix_annotation_events_annotation", "annotation_id", "id"),
        Index("ix_annotation_events_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    annotation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("annotations.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(8))
    before: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    after: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    diff: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"AnnotationEvent(annotation_id={self.annotation_id!r}, kind={self.kind!r})"
