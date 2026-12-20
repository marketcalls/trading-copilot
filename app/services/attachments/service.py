"""Image attachments: create, edit, delete, send with a message, hand to the model.

Ownership is checked on every access: an attachment belongs to the user who
uploaded it (``attachments.user_id``), and any id of another user's
attachment behaves exactly like an id that does not exist (404), so ids
cannot be probed.

Lifecycle:

1. ``create_many``: each file is validated (validate.py), deduplicated by
   sha256 (same bytes reuse the stored files), written with its thumbnail
   and LLM copy (store.py) and recorded, unsent.
2. ``update`` changes the caption and the chart links; ``delete_unsent``
   removes an attachment that was not sent yet.
3. ``check_for_message`` validates the ids a chat message refers to
   (owned, unsent, count and total size within the limits) and ``claim``
   attaches them to the stored user message in one conditional UPDATE, so
   two messages can never both take the same attachment.
4. ``to_agno_images`` builds the Agno images from the LLM copies, the only
   copy a model ever sees (metadata stripped, size capped).
5. ``cleanup_orphans`` removes attachments that were never sent and are
   older than ``orphan_hours``, and their files when no row refers to them.

Concurrency (one server process, many request threads):

* decoding and re-encoding run under ``_PROCESSING`` (a bounded semaphore),
  so parallel uploads cannot each hold several full-size pixel buffers;
* every delete is conditional (``message_id`` and ``sent_at`` still NULL in
  the DELETE itself), so a row that ``claim`` attached to a message a moment
  earlier is never removed;
* reusing a stored file set (dedupe) and removing unreferenced files both
  run under ``_FILES_LOCK``, so a reference count can never miss a row that
  is about to point at the files it unlinks.

Dedupe is per user: only the uploader's own rows are reused, so the
``deduplicated`` flag says nothing about other accounts' uploads.

Paths never leave this package: the dicts returned for the API and the
tools carry ids and authenticated URLs only.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, literal_column, select, update
from sqlalchemy.orm import Session

from app.db.models import Attachment, LessonAttachment
from app.services.attachments.limits import MB, UploadLimits, load_limits
from app.services.attachments.store import AttachmentStore, mime_for
from app.services.attachments.validate import UploadError, ValidatedImage, validate_image

logger = logging.getLogger(__name__)

MAX_CAPTION: Final = 500
MAX_NAME: Final = 120
# 2100-01-01, the same ceiling as chart anchor times.
MAX_EPOCH: Final = 4_102_444_800
_ID_RE: Final = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_NAME_UNSAFE: Final = re.compile(r"[^A-Za-z0-9 ._()-]+")
LINK_FIELDS: Final[tuple[str, ...]] = ("symbol", "exchange", "timeframe", "range_from", "range_to")
# Images decoded and re-encoded at once in this process. Each holds a full
# decoded picture (up to max_pixels x 4 bytes), so the default executor's
# 32 threads must not all do it together.
MAX_PARALLEL_PROCESSING: Final = 2
_PROCESSING: Final = threading.BoundedSemaphore(MAX_PARALLEL_PROCESSING)
# Guards "which rows point at these files" against a concurrent reuse.
_FILES_LOCK: Final = threading.Lock()

Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class UploadedFile:
    """One file of a multipart upload (the declared type is not kept: never trusted)."""

    name: str | None
    data: bytes


def not_found() -> UploadError:
    return UploadError("attachment not found", "not_found", 404)


# Cleaning user input.


def clean_name(raw: Any) -> str | None:
    """A display label from the browser's file name: base name, safe characters."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    base = re.split(r"[\\/]", raw)[-1]
    base = unicodedata.normalize("NFKC", base)
    base = _NAME_UNSAFE.sub("_", base).strip(" ._")
    return base[:MAX_NAME] or None


def clean_caption(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise UploadError("caption must be text")
    # Keep line breaks and tabs; drop other control characters.
    text = "".join(c for c in raw if c in "\n\t" or unicodedata.category(c)[0] != "C").strip()
    if len(text) > MAX_CAPTION:
        raise UploadError(f"caption is longer than {MAX_CAPTION} characters")
    return text or None


def _epoch(value: Any, what: str) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise UploadError(f"{what} must be epoch seconds")
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise UploadError(f"{what} must be epoch seconds") from None
    if not isinstance(value, int | float) or value != value:  # NaN is not equal to itself
        raise UploadError(f"{what} must be epoch seconds")
    number = int(value)
    if not 0 <= number <= MAX_EPOCH:
        raise UploadError(f"{what} is out of range")
    return number


def clean_links(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The chart links present in ``raw``, validated (a present None clears one)."""
    from app.services.chart.common import series_identity, timeframe_code
    from app.services.chart.errors import ChartError

    links: dict[str, Any] = {}
    symbol, exchange = raw.get("symbol"), raw.get("exchange")
    if "symbol" in raw or "exchange" in raw:
        if symbol in (None, "") and exchange in (None, ""):
            links["symbol"] = links["exchange"] = None
        elif symbol in (None, "") or exchange in (None, ""):
            raise UploadError("symbol and exchange go together")
        else:
            try:
                links["symbol"], links["exchange"] = series_identity(symbol, exchange)
            except ChartError as exc:
                raise UploadError(exc.message) from exc
    if "timeframe" in raw:
        value = raw.get("timeframe")
        if value in (None, ""):
            links["timeframe"] = None
        else:
            try:
                links["timeframe"] = timeframe_code(value)
            except ChartError as exc:
                raise UploadError(exc.message) from exc
    for key in ("range_from", "range_to"):
        if key in raw:
            links[key] = _epoch(raw.get(key), key)
    return links


# Serialisation.


# Originals a browser cannot show: the full-size view uses the LLM copy
# (re-encoded as JPEG or PNG) and the original stays available for download.
NOT_DISPLAYABLE: Final[frozenset[str]] = frozenset({"image/heic"})


def urls(attachment_id: str, mime: str | None = None) -> dict[str, str]:
    """The authenticated file URLs of an attachment.

    ``url`` is what the page shows full size (the original, or the LLM copy
    for HEIC, which Chrome and Firefox cannot decode); ``original_url``
    always names the original bytes.
    """
    base = f"/attachments/{attachment_id}"
    original = f"{base}/original"
    llm = f"{base}/llm"
    return {
        "url": llm if mime in NOT_DISPLAYABLE else original,
        "original_url": original,
        "thumb_url": f"{base}/thumb",
        "llm_url": llm,
    }


def to_dict(row: Attachment, *, deduplicated: bool | None = None) -> dict[str, Any]:
    """The public view of an attachment: ids and authenticated URLs, never paths."""
    out: dict[str, Any] = {
        "id": row.id,
        **urls(row.id, row.mime),
        "width": row.width,
        "height": row.height,
        "mime": row.mime,
        "bytes": row.bytes,
        "sha256": row.sha256,
        "name": row.original_name,
        "caption": row.caption,
        "symbol": row.symbol,
        "exchange": row.exchange,
        "timeframe": row.timeframe,
        "range_from": row.range_from,
        "range_to": row.range_to,
        "message_id": row.message_id,
        "lesson_id": row.lesson_id,
        "sent": row.sent_at is not None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if deduplicated is not None:
        out["deduplicated"] = deduplicated
    return out


def model_view(row: Attachment) -> dict[str, Any]:
    """What the model may know about an attachment (no paths, no URLs)."""
    return {
        "attachment_id": row.id,
        "mime": row.mime,
        "width": row.width,
        "height": row.height,
        "caption": row.caption,
        "symbol": row.symbol,
        "exchange": row.exchange,
        "timeframe": row.timeframe,
        "range_from": row.range_from,
        "range_to": row.range_to,
        "sent_with_message": row.message_id,
    }


class AttachmentService:
    """Cheap to build per request: holds the store and a clock."""

    def __init__(self, store: AttachmentStore, *, clock: Clock | None = None) -> None:
        self.store = store
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        return self._clock()

    # Create.

    def create_many(
        self,
        db: Session,
        user_id: int,
        files: Sequence[UploadedFile],
        *,
        captions: Sequence[str | None] = (),
        links: Mapping[str, Any] | None = None,
        limits: UploadLimits | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Store each acceptable file; returns (created, per-file errors).

        Whole-request limits (no file, too many files, total size) raise
        UploadError; a single bad file is reported in the error list and the
        others are still stored.
        """
        limits = limits or load_limits(db)
        if not files:
            raise UploadError("no file was uploaded", "no_files")
        if len(files) > limits.max_files_per_message:
            raise UploadError(
                f"at most {limits.max_files_per_message} images per message",
                "too_many_files",
                413,
            )
        total = sum(len(f.data) for f in files)
        if total > limits.max_total_bytes:
            raise UploadError(
                f"the images add up to {total / MB:.1f} MB, more than the limit of "
                f"{limits.max_total_mb:g} MB per message",
                "too_large_total",
                413,
            )
        self._check_unsent_quota(db, user_id, total, limits)
        clean = clean_links(links or {})
        start, end = clean.get("range_from"), clean.get("range_to")
        if start is not None and end is not None and start >= end:
            raise UploadError("range_from must be before range_to")
        created: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for index, upload in enumerate(files):
            name = clean_name(upload.name)
            try:
                caption = clean_caption(captions[index] if index < len(captions) else None)
                row, deduplicated = self._create_one(
                    db, user_id, upload, name, caption, clean, limits
                )
            except UploadError as exc:
                errors.append(
                    {
                        "index": index,
                        "name": name,
                        "error": exc.message,
                        "error_type": exc.error_type,
                    }
                )
                continue
            created.append(to_dict(row, deduplicated=deduplicated))
        return created, errors

    @staticmethod
    def unsent_bytes(db: Session, user_id: int) -> int:
        """Bytes of the user's uploads that were not sent with a message yet."""
        return int(
            db.scalar(
                select(func.coalesce(func.sum(Attachment.bytes), 0)).where(
                    Attachment.user_id == user_id,
                    Attachment.message_id.is_(None),
                    Attachment.sent_at.is_(None),
                )
            )
            or 0
        )

    def _check_unsent_quota(
        self, db: Session, user_id: int, incoming: int, limits: UploadLimits
    ) -> None:
        """Refuse an upload once unsent images would pass ``max_unsent_mb``.

        Unsent uploads stay on disk until the orphan cleanup (``orphan_hours``),
        so without this cap a paste handler firing in a loop, or a script with
        the session cookie, could fill the disk the database lives on.
        """
        if self.unsent_bytes(db, user_id) + incoming > limits.max_unsent_bytes:
            raise UploadError(
                "too many unsent images, send or remove some first "
                f"(at most {limits.max_unsent_mb:g} MB of images waiting to be sent)",
                "unsent_quota",
                413,
            )

    def _create_one(
        self,
        db: Session,
        user_id: int,
        upload: UploadedFile,
        name: str | None,
        caption: str | None,
        links: Mapping[str, Any],
        limits: UploadLimits,
    ) -> tuple[Attachment, bool]:
        digest = hashlib.sha256(upload.data).hexdigest()
        now = self._now()
        with _PROCESSING:
            validated = validate_image(upload.data, limits)
            try:
                reused = self._insert_reused(
                    db, user_id, upload, validated, digest, name, caption, links, now
                )
                if reused is not None:
                    return reused, True
                try:
                    files, _ = self.store.write_set(validated, limits, now)
                except UploadError:
                    raise
                except Exception as exc:
                    # Pillow raises SyntaxError, struct.error, ValueError,
                    # OSError and others for odd files that still decode;
                    # any of them is this file's problem, not the request's.
                    # Only the type is logged, never the bytes.
                    logger.warning(
                        "An uploaded image could not be processed (%s)", type(exc).__name__
                    )
                    raise UploadError("the image could not be processed", "invalid_image") from None
            finally:
                validated.image.close()
        paths = (files.path, files.thumbnail_path, files.llm_path)
        row = self._new_row(user_id, upload, validated, digest, paths, name, caption, links, now)
        try:
            db.add(row)
            db.commit()
        except Exception:
            db.rollback()
            # Files written for this row only must not outlive a failed insert.
            self.store.remove(*paths)
            raise
        return row, False

    @staticmethod
    def _new_row(
        user_id: int,
        upload: UploadedFile,
        validated: ValidatedImage,
        digest: str,
        paths: tuple[str, str, str],
        name: str | None,
        caption: str | None,
        links: Mapping[str, Any],
        now: datetime,
    ) -> Attachment:
        return Attachment(
            id=str(uuid.uuid4()),
            user_id=user_id,
            path=paths[0],
            thumbnail_path=paths[1],
            llm_path=paths[2],
            mime=validated.kind.mime,
            width=validated.width,
            height=validated.height,
            bytes=len(upload.data),
            sha256=digest,
            original_name=name,
            caption=caption,
            created_at=now,
            **{k: v for k, v in links.items() if k in LINK_FIELDS},
        )

    def _insert_reused(
        self,
        db: Session,
        user_id: int,
        upload: UploadedFile,
        validated: ValidatedImage,
        digest: str,
        name: str | None,
        caption: str | None,
        links: Mapping[str, Any],
        now: datetime,
    ) -> Attachment | None:
        """A new row sharing the user's stored file set of the same bytes, or None.

        The lookup and the commit run under ``_FILES_LOCK``: a concurrent
        delete counts references under the same lock, so it either sees this
        row or finishes unlinking before the files are checked here.
        """
        with _FILES_LOCK:
            existing = self._reusable(db, user_id, digest)
            if existing is None:
                return None
            paths = (existing.path, existing.thumbnail_path, existing.llm_path)
            row = self._new_row(
                user_id, upload, validated, digest, paths, name, caption, links, now
            )
            try:
                db.add(row)
                db.commit()
            except Exception:
                db.rollback()
                raise
            return row

    def _reusable(self, db: Session, user_id: int, digest: str) -> Attachment | None:
        """The user's stored row with the same bytes whose three files are still on disk.

        Scoped to the uploader: a match across accounts would tell a second
        user that someone else once uploaded those exact bytes.
        """
        rows = db.scalars(
            select(Attachment)
            .where(Attachment.sha256 == digest, Attachment.user_id == user_id)
            .order_by(Attachment.created_at)
        )
        for row in rows:
            if all(self.store.exists(p) for p in (row.path, row.thumbnail_path, row.llm_path)):
                return row
        return None

    # Read and edit.

    def get_owned(self, db: Session, user_id: int, attachment_id: Any) -> Attachment:
        """The user's attachment, or UploadError 404 (also for another user's id)."""
        if not isinstance(attachment_id, str) or not _ID_RE.match(attachment_id):
            raise not_found()
        row = db.get(Attachment, attachment_id)
        if row is None or row.user_id != user_id:
            raise not_found()
        return row

    def update(
        self, db: Session, user_id: int, attachment_id: Any, changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Change the caption and the chart links (allowed before and after sending)."""
        row = self.get_owned(db, user_id, attachment_id)
        unknown = sorted(set(changes) - {"caption", *LINK_FIELDS})
        if unknown:
            raise UploadError(f"unknown field(s): {', '.join(unknown)}")
        if "caption" in changes:
            row.caption = clean_caption(changes.get("caption"))
        for key, value in clean_links(changes).items():
            setattr(row, key, value)
        if (
            row.range_from is not None
            and row.range_to is not None
            and row.range_from >= row.range_to
        ):
            db.rollback()
            raise UploadError("range_from must be before range_to")
        db.commit()
        return to_dict(row)

    def delete_unsent(self, db: Session, user_id: int, attachment_id: Any) -> None:
        """Remove an attachment that was not sent yet (409 once it was)."""
        row = self.get_owned(db, user_id, attachment_id)
        if row.sent_at is not None or row.message_id is not None:
            raise UploadError(
                "this image was already sent with a message and cannot be deleted",
                "already_sent",
                409,
            )
        paths = (row.path, row.thumbnail_path, row.llm_path)
        row_id = row.id
        db.expunge(row)
        # Conditional: claim() may have attached it to a message since the read.
        result = db.execute(
            delete(Attachment)
            .where(
                Attachment.id == row_id,
                Attachment.user_id == user_id,
                Attachment.message_id.is_(None),
                Attachment.sent_at.is_(None),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            db.rollback()
            raise UploadError(
                "this image was already sent with a message and cannot be deleted",
                "already_sent",
                409,
            )
        db.commit()
        self._remove_unreferenced(db, paths)

    def _remove_unreferenced(self, db: Session, paths: Iterable[str]) -> None:
        """Unlink each file no row points at any more (under ``_FILES_LOCK``)."""
        with _FILES_LOCK:
            for path in paths:
                in_use = db.scalar(
                    select(func.count())
                    .select_from(Attachment)
                    .where(
                        (Attachment.path == path)
                        | (Attachment.thumbnail_path == path)
                        | (Attachment.llm_path == path)
                    )
                )
                if not in_use:
                    self.store.remove(path)

    # Sending with a message.

    def check_for_message(
        self,
        db: Session,
        user_id: int,
        attachment_ids: Any,
        limits: UploadLimits | None = None,
    ) -> list[Attachment]:
        """The rows a new chat message refers to, in order, or UploadError."""
        if attachment_ids in (None, []):
            return []
        if not isinstance(attachment_ids, list) or not all(
            isinstance(i, str) for i in attachment_ids
        ):
            raise UploadError("attachment_ids must be a list of ids")
        limits = limits or load_limits(db)
        if len(attachment_ids) != len(set(attachment_ids)):
            raise UploadError("attachment_ids has duplicates")
        if len(attachment_ids) > limits.max_files_per_message:
            raise UploadError(
                f"at most {limits.max_files_per_message} images per message", "too_many_files", 413
            )
        rows = [self.get_owned(db, user_id, i) for i in attachment_ids]
        if any(r.sent_at is not None or r.message_id is not None for r in rows):
            raise UploadError(
                "an image was already sent with another message; attach it again",
                "already_sent",
                409,
            )
        total = sum(r.bytes for r in rows)
        if total > limits.max_total_bytes:
            raise UploadError(
                f"the images add up to more than {limits.max_total_mb:g} MB per message",
                "too_large_total",
                413,
            )
        return self._upload_order(db, rows)

    @staticmethod
    def _upload_order(db: Session, rows: list[Attachment]) -> list[Attachment]:
        """``rows`` in upload order, the order for_messages lists a message's images.

        The prompt, the images the model sees, the trace and the history must
        agree on one order; upload order is the one stored (created_at, then
        SQLite's rowid for ties), so the request's order is not trusted.
        """
        by_id = {r.id: r for r in rows}
        ordered = db.scalars(
            select(Attachment.id)
            .where(Attachment.id.in_(list(by_id)))
            .order_by(Attachment.created_at, literal_column("attachments.rowid"))
        ).all()
        return [by_id[i] for i in ordered]

    def copy_for_resend(
        self,
        db: Session,
        user_id: int,
        session_id: str,
        attachment_ids: Any,
        *,
        commit: bool = True,
    ) -> Any:
        """Ids for sending images again in the same chat (after a model switch).

        An id already sent with a message of ``session_id`` is replaced by a
        new, unsent row that shares the stored files, caption and chart
        links; unsent ids are kept as they are. Anything else is returned
        unchanged so check_for_message reports it (404, 409, malformed).
        The first message keeps its own rows, so its images never move.

        With ``commit=False`` the copies are only flushed: the caller checks
        the rest of its request and commits, or rolls back and leaves no
        orphan rows behind.
        """
        from app.db.models import ChatMessage

        if not isinstance(attachment_ids, list) or not all(
            isinstance(i, str) for i in attachment_ids
        ):
            return attachment_ids
        if len(attachment_ids) != len(set(attachment_ids)):
            # Copies would hide the duplicate from check_for_message.
            return attachment_ids
        out: list[str] = []
        for attachment_id in attachment_ids:
            try:
                row = self.get_owned(db, user_id, attachment_id)
            except UploadError:
                out.append(attachment_id)
                continue
            message = db.get(ChatMessage, row.message_id) if row.message_id else None
            if message is None or message.session_id != session_id:
                out.append(attachment_id)
                continue
            copy = Attachment(
                id=str(uuid.uuid4()),
                user_id=user_id,
                path=row.path,
                thumbnail_path=row.thumbnail_path,
                llm_path=row.llm_path,
                mime=row.mime,
                width=row.width,
                height=row.height,
                bytes=row.bytes,
                sha256=row.sha256,
                original_name=row.original_name,
                caption=row.caption,
                created_at=self._now(),
                **{k: getattr(row, k) for k in LINK_FIELDS},
            )
            db.add(copy)
            out.append(copy.id)
        if commit:
            db.commit()
        else:
            db.flush()
        return out

    def claim(
        self, db: Session, user_id: int, attachment_ids: Sequence[str], message_id: str
    ) -> bool:
        """Attach unsent attachments to a stored message, all or none."""
        if not attachment_ids:
            return True
        result = db.execute(
            update(Attachment)
            .where(
                Attachment.id.in_(list(attachment_ids)),
                Attachment.user_id == user_id,
                Attachment.message_id.is_(None),
                Attachment.sent_at.is_(None),
            )
            .values(message_id=message_id, sent_at=self._now())
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != len(attachment_ids):  # type: ignore[attr-defined]
            db.rollback()
            return False
        db.commit()
        return True

    def for_messages(
        self, db: Session, message_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Public dicts of the attachments of each message id (oldest first)."""
        if not message_ids:
            return {}
        found: dict[str, list[dict[str, Any]]] = {}
        rows = db.scalars(
            select(Attachment)
            .where(Attachment.message_id.in_(list(message_ids)))
            # Upload order: created_at ties under a fixed clock, so SQLite's
            # rowid (insertion order) breaks them.
            .order_by(Attachment.created_at, literal_column("attachments.rowid"))
        )
        for row in rows:
            found.setdefault(str(row.message_id), []).append(to_dict(row))
        return found

    # The model's copy.

    def llm_bytes(self, row: Attachment) -> tuple[bytes, str]:
        """The LLM copy's bytes and media type."""
        return self.store.read(row.llm_path), mime_for(row.llm_path)

    def to_agno_images(self, db: Session, user_id: int, attachment_ids: Sequence[str]) -> list[Any]:
        """Agno Image objects built from the LLM copies of the user's attachments."""
        from agno.media import Image

        images: list[Any] = []
        for attachment_id in attachment_ids:
            row = self.get_owned(db, user_id, attachment_id)
            content, mime = self.llm_bytes(row)
            images.append(Image(content=content, mime_type=mime, id=row.id))
        return images

    # Cleanup.

    def cleanup_orphans(self, db: Session, limits: UploadLimits | None = None) -> int:
        """Delete unsent attachments older than ``orphan_hours``; returns how many."""
        limits = limits or load_limits(db)
        cutoff = self._now() - timedelta(hours=limits.orphan_hours)
        in_lessons = select(LessonAttachment.attachment_id)
        rows = list(
            db.scalars(
                select(Attachment).where(
                    Attachment.sent_at.is_(None),
                    Attachment.message_id.is_(None),
                    Attachment.lesson_id.is_(None),
                    Attachment.created_at < cutoff,
                    Attachment.id.not_in(in_lessons),
                )
            )
        )
        if not rows:
            self.store.sweep_temp(limits.orphan_hours * 3600)
            return 0
        paths = {p for r in rows for p in (r.path, r.thumbnail_path, r.llm_path)}
        # The predicates are repeated in the DELETE: a row claimed for a
        # message (or linked to a lesson) since the SELECT must survive.
        result = db.execute(
            delete(Attachment)
            .where(
                Attachment.id.in_([r.id for r in rows]),
                Attachment.sent_at.is_(None),
                Attachment.message_id.is_(None),
                Attachment.lesson_id.is_(None),
                Attachment.created_at < cutoff,
                Attachment.id.not_in(in_lessons),
            )
            .execution_options(synchronize_session=False)
        )
        removed = int(result.rowcount or 0)  # type: ignore[attr-defined]
        db.commit()
        db.expire_all()
        self._remove_unreferenced(db, paths)
        self.store.sweep_temp(limits.orphan_hours * 3600)
        logger.info("Removed %d unsent attachment(s)", removed)
        return removed
