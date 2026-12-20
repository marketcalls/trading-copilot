"""Image attachments of chat messages and lessons, and the agent's reading of each.

An ``attachments`` row is one uploaded image. Three files belong to it, all
under ``<data dir>/uploads`` and stored as paths relative to that folder:

* ``path``: the original bytes exactly as uploaded (kept for the record;
  a HEIC original stays HEIC);
* ``thumbnail_path``: a small re-encoded preview for the chat and lessons;
* ``llm_path``: the copy a vision model sees, re-encoded with its longest
  side capped and every EXIF and metadata block stripped.

Files are deduplicated by ``sha256`` of the original: a second upload of the
same bytes gets its own row (its own caption, links and message) that points
at the files already stored, so a file is removed from disk only when no row
refers to it any more.

Files are never served from a public folder: only the authenticated routes
in app/api/routes/attachments.py read them, after an ownership check, which
is why the row carries ``user_id`` (the message it belongs to is unknown
until the message is sent). ``sent_at`` marks that the attachment went out
with a message; an attachment that never did is an orphan the cleanup
removes after a day.

``image_readings`` keeps what the Analyst said it saw in an image: the
structured markings it recorded with ``record_image_markings`` (kind,
label, estimated prices and times, confidence), with the message and the
model that produced them, for traceability and for lessons.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Media types an attachment row may record (the original's sniffed type).
ATTACHMENT_MIME_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp", "image/heic")


class Attachment(Base):
    """One uploaded image with its stored files, caption and chart links."""

    __tablename__ = "attachments"
    __table_args__ = (
        Index("ix_attachments_user_created", "user_id", "created_at"),
        Index("ix_attachments_message", "message_id"),
        Index("ix_attachments_sha256", "sha256"),
    )

    # uuid4: it appears in URLs, and an unguessable id costs nothing.
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    # The user message the image was sent with (null until it is sent).
    message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    # A lesson the image was attached to directly (Teach mode, lesson page).
    lesson_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True
    )
    # Paths relative to <data dir>/uploads; never shown to the model or the page.
    path: Mapped[str] = mapped_column(String(255))
    thumbnail_path: Mapped[str] = mapped_column(String(255))
    llm_path: Mapped[str] = mapped_column(String(255))
    mime: Mapped[str] = mapped_column(String(32))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    # The file name the browser sent, cleaned to a safe display label.
    original_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Links to the chart the image is about (pre-filled from the workspace).
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # UTC epoch seconds of the date range the image shows.
    range_from: Mapped[int | None] = mapped_column(Integer, nullable=True)
    range_to: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"Attachment(id={self.id!r}, mime={self.mime!r}, message_id={self.message_id!r})"


class ImageReading(Base):
    """The Analyst's structured reading of one image (record_image_markings).

    ``markings`` is ``[{kind, label, price_est | price_range_est, time_est |
    time_range_est, confidence, notes}]`` as validated by the tool; the
    newest reading of an attachment is the one describe_image returns.
    """

    __tablename__ = "image_readings"
    __table_args__ = (Index("ix_image_readings_attachment", "attachment_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attachment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("attachments.id", ondelete="CASCADE")
    )
    # The assistant message whose turn recorded the reading.
    message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    markings: Mapped[Any] = mapped_column(JSON)
    # Free-text summary of what the model saw (levels, zones, labels).
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # provider/slug of the model that read the image.
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ImageReading(id={self.id!r}, attachment_id={self.attachment_id!r})"
