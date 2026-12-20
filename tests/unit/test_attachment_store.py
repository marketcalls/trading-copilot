"""Attachment files: layout, sha256 dedupe, derived copies, metadata stripping, cleanup."""

from __future__ import annotations

import io
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from app.db.models import Attachment
from app.db.repositories import users as users_repo
from app.services.attachments.limits import UploadLimits
from app.services.attachments.service import AttachmentService, UploadedFile
from app.services.attachments.store import (
    AttachmentStore,
    PathEscapeError,
    encode_llm_copy,
    encode_thumbnail,
)
from app.services.attachments.validate import UploadError, validate_image
from tests.fixtures import image_files as files

NOW = datetime(2026, 3, 14, 10, 0, tzinfo=UTC)
LIMITS = UploadLimits()


class Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def user_id(db: Session) -> int:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def service(tmp_path: Path, clock: Clock) -> AttachmentService:
    return AttachmentService(AttachmentStore(tmp_path / "uploads"), clock=clock)


def _create(service: AttachmentService, db: Session, user_id: int, data: bytes, **kw: object):
    created, errors = service.create_many(
        db, user_id, [UploadedFile(name="chart.png", data=data)], **kw
    )
    assert errors == [], errors
    return created[0]


def _open(path: Path) -> Image.Image:
    return Image.open(io.BytesIO(path.read_bytes()))


# Layout.


def test_files_are_laid_out_by_year_and_month(
    service: AttachmentService, db: Session, user_id: int, tmp_path: Path
) -> None:
    item = _create(service, db, user_id, files.png())
    row = db.get(Attachment, item["id"])
    assert row is not None
    stem = r"[0-9a-f]{32}"
    assert re.fullmatch(rf"2026/03/{stem}\.png", row.path)
    assert re.fullmatch(rf"2026/03/{stem}\.thumb\.jpg", row.thumbnail_path)
    assert re.fullmatch(rf"2026/03/{stem}\.llm\.png", row.llm_path)
    root = tmp_path / "uploads"
    # The original is kept byte for byte.
    assert (root / row.path).read_bytes() == files.png()
    assert (root / row.thumbnail_path).is_file()
    assert (root / row.llm_path).is_file()
    # No temporary file is left behind.
    assert not list(root.rglob(".tmp-*"))


def test_public_dict_never_carries_paths(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    item = _create(service, db, user_id, files.png(), captions=["support at 22,500"])
    assert item["url"] == f"/attachments/{item['id']}/original"
    assert item["thumb_url"] == f"/attachments/{item['id']}/thumb"
    assert item["caption"] == "support at 22,500"
    assert item["deduplicated"] is False
    assert len(item["sha256"]) == 64
    assert "path" not in item and "llm_path" not in item
    assert "2026/03" not in str(item)


def test_jpeg_source_gets_a_jpeg_llm_copy(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    row = db.get(Attachment, _create(service, db, user_id, files.jpeg())["id"])
    assert row is not None
    assert row.path.endswith(".jpg") and row.llm_path.endswith(".llm.jpg")
    assert row.mime == "image/jpeg"


# Dedupe.


def test_same_bytes_reuse_the_stored_files(
    service: AttachmentService, db: Session, user_id: int, tmp_path: Path
) -> None:
    first = _create(service, db, user_id, files.png(), captions=["one"])
    second = _create(service, db, user_id, files.png(), captions=["two"])
    assert first["id"] != second["id"]
    assert second["deduplicated"] is True
    a, b = db.get(Attachment, first["id"]), db.get(Attachment, second["id"])
    assert a is not None and b is not None
    assert (a.path, a.thumbnail_path, a.llm_path) == (b.path, b.thumbnail_path, b.llm_path)
    assert a.caption == "one" and b.caption == "two"
    # One file set on disk.
    assert len(list((tmp_path / "uploads").rglob("*.png"))) == 2  # original + llm copy


def test_deleting_one_of_two_shared_rows_keeps_the_files(
    service: AttachmentService, db: Session, user_id: int, tmp_path: Path
) -> None:
    first = _create(service, db, user_id, files.png())
    second = _create(service, db, user_id, files.png())
    row = db.get(Attachment, second["id"])
    assert row is not None
    original = tmp_path / "uploads" / row.path
    service.delete_unsent(db, user_id, first["id"])
    assert original.is_file()
    service.delete_unsent(db, user_id, second["id"])
    assert not original.exists()


def test_dedupe_rewrites_files_that_went_missing(
    service: AttachmentService, db: Session, user_id: int, tmp_path: Path
) -> None:
    first = _create(service, db, user_id, files.png())
    row = db.get(Attachment, first["id"])
    assert row is not None
    (tmp_path / "uploads" / row.llm_path).unlink()
    second = _create(service, db, user_id, files.png())
    assert second["deduplicated"] is False


# Derived copies.


def test_llm_copy_caps_the_longest_side_and_keeps_the_aspect() -> None:
    validated = validate_image(files.png(4000, 1000), LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, UploadLimits(llm_max_side=1024))
    thumb = encode_thumbnail(validated.image, UploadLimits(thumb_max_side=200))
    assert (llm.width, llm.height) == (1024, 256)
    assert (thumb.width, thumb.height) == (200, 50)
    with Image.open(io.BytesIO(llm.data)) as picture:
        assert picture.format == "PNG" and picture.size == (1024, 256)
    with Image.open(io.BytesIO(thumb.data)) as picture:
        assert picture.format == "JPEG" and picture.size == (200, 50)


def test_small_images_are_not_upscaled() -> None:
    validated = validate_image(files.png(40, 30), LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    assert (llm.width, llm.height) == (40, 30)


def test_exif_is_stripped_from_the_llm_copy_and_the_thumbnail(
    service: AttachmentService, db: Session, user_id: int, tmp_path: Path
) -> None:
    data = files.jpeg(exif=True)
    with Image.open(io.BytesIO(data)) as source:
        assert source.getexif()  # the upload really carries EXIF (GPS, make)
    row = db.get(Attachment, _create(service, db, user_id, data)["id"])
    assert row is not None
    root = tmp_path / "uploads"
    for relative in (row.llm_path, row.thumbnail_path):
        raw = (root / relative).read_bytes()
        assert b"Exif" not in raw
        assert b"TestCam" not in raw
        with _open(root / relative) as picture:
            assert not picture.getexif()
            assert "exif" not in picture.info
    # The original is kept as uploaded (only the owner can fetch it).
    assert (root / row.path).read_bytes() == data


def test_png_text_chunks_are_stripped() -> None:
    validated = validate_image(files.png_with_text(), LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    assert b"secret camera note" not in llm.data
    with Image.open(io.BytesIO(llm.data)) as picture:
        assert "Comment" not in picture.info


def test_exif_orientation_is_applied_before_stripping() -> None:
    # Orientation 6 means "rotate 90 degrees": a 40x30 photo is shown 30x40.
    validated = validate_image(files.jpeg(40, 30, orientation=6), LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    assert (llm.width, llm.height) == (30, 40)


def test_transparent_png_keeps_alpha_in_the_llm_copy() -> None:
    validated = validate_image(files.rgba_png(), LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    with Image.open(io.BytesIO(llm.data)) as picture:
        assert picture.mode == "RGBA"


# Store safety.


def test_resolve_refuses_paths_outside_the_uploads_folder(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path / "uploads")
    for bad in ("../copilot.db", "/etc/passwd", "2026/../../x", ""):
        with pytest.raises(PathEscapeError):
            store.resolve(bad)


# Per-request limits.


def test_too_many_files_in_one_upload(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    uploads = [UploadedFile(name=f"{i}.png", data=files.png()) for i in range(3)]
    with pytest.raises(UploadError) as info:
        service.create_many(db, user_id, uploads, limits=UploadLimits(max_files_per_message=2))
    assert info.value.error_type == "too_many_files"


def test_one_bad_file_does_not_stop_the_others(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    uploads = [
        UploadedFile(name="ok.png", data=files.png()),
        UploadedFile(name="evil.svg", data=files.SVG),
    ]
    created, errors = service.create_many(db, user_id, uploads)
    assert len(created) == 1
    assert len(errors) == 1
    assert errors[0]["index"] == 1
    assert errors[0]["name"] == "evil.svg"
    assert errors[0]["error_type"] == "unsupported_type"


# Orphans.


def test_unsent_uploads_older_than_a_day_are_cleaned_up(
    service: AttachmentService, db: Session, user_id: int, clock: Clock, tmp_path: Path
) -> None:
    old = _create(service, db, user_id, files.png())
    clock.value = NOW + timedelta(hours=20)
    fresh = _create(service, db, user_id, files.jpeg())
    sent = _create(service, db, user_id, files.webp())
    sent_row = db.get(Attachment, sent["id"])
    assert sent_row is not None
    sent_row.sent_at = NOW
    db.commit()
    old_row = db.get(Attachment, old["id"])
    assert old_row is not None
    old_file = tmp_path / "uploads" / old_row.path

    clock.value = NOW + timedelta(hours=30)
    assert service.cleanup_orphans(db) == 1
    db.expire_all()
    assert db.get(Attachment, old["id"]) is None
    assert not old_file.exists()
    assert db.get(Attachment, fresh["id"]) is not None
    assert db.get(Attachment, sent["id"]) is not None


def test_sent_attachments_cannot_be_deleted(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    item = _create(service, db, user_id, files.png())
    row = db.get(Attachment, item["id"])
    assert row is not None
    row.sent_at = NOW
    db.commit()
    with pytest.raises(UploadError) as info:
        service.delete_unsent(db, user_id, item["id"])
    assert info.value.status_code == 409


def test_links_and_caption_are_validated(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    item = _create(
        service,
        db,
        user_id,
        files.png(),
        links={"symbol": "nifty", "exchange": "nse_index", "timeframe": "1H"},
    )
    assert (item["symbol"], item["exchange"], item["timeframe"]) == ("NIFTY", "NSE_INDEX", "1h")
    updated = service.update(db, user_id, item["id"], {"caption": "  zone  ", "range_from": 100})
    assert updated["caption"] == "zone"
    with pytest.raises(UploadError):
        service.update(db, user_id, item["id"], {"range_to": 50})
    with pytest.raises(UploadError):
        service.update(db, user_id, item["id"], {"path": "x"})
    with pytest.raises(UploadError):
        service.update(db, user_id, item["id"], {"caption": "x" * 600})
