"""Review fixes of the upload path: damaged EXIF, memory and CPU bounds, races,
per-user dedupe and the unsent-upload quota."""

from __future__ import annotations

import io
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageOps
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Attachment, ChatMessage
from app.db.repositories import chat as chat_repo
from app.db.repositories import users as users_repo
from app.services.attachments import service as service_module
from app.services.attachments import store as store_module
from app.services.attachments.limits import UploadLimits
from app.services.attachments.service import AttachmentService, UploadedFile
from app.services.attachments.store import AttachmentStore, encode_llm_copy, encode_thumbnail
from app.services.attachments.validate import UploadError, validate_image
from tests.fixtures import image_files as files

NOW = datetime(2026, 3, 14, 10, 0, tzinfo=UTC)
LIMITS = UploadLimits()


@pytest.fixture
def user_id(db: Session) -> int:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


@pytest.fixture
def service(tmp_path: Path) -> AttachmentService:
    return AttachmentService(AttachmentStore(tmp_path / "uploads"), clock=lambda: NOW)


def _upload(name: str, data: bytes) -> UploadedFile:
    return UploadedFile(name=name, data=data)


# 1. Damaged EXIF is ignored, never a 500.


@pytest.mark.parametrize("make", [files.png_bad_exif, files.webp_bad_exif])
def test_damaged_exif_does_not_break_the_copies(make: Any) -> None:
    validated = validate_image(make(), LIMITS)
    with pytest.raises(SyntaxError):
        # The trap: Pillow itself refuses the EXIF block.
        ImageOps.exif_transpose(validated.image)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    thumb = encode_thumbnail(validated.image, LIMITS)
    assert (llm.width, llm.height) == (64, 48)
    assert thumb.width == 64


def test_damaged_exif_uploads_are_stored_with_the_rest(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    created, errors = service.create_many(
        db,
        user_id,
        [
            _upload("good.png", files.png()),
            _upload("bad.png", files.png_bad_exif()),
            _upload("bad.webp", files.webp_bad_exif()),
        ],
    )
    assert errors == []
    assert len(created) == 3


@pytest.mark.parametrize("error", [SyntaxError("x"), OSError("x"), ValueError("x"), MemoryError()])
def test_any_processing_error_is_a_per_file_error(
    service: AttachmentService,
    db: Session,
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    real = service.store.write_set

    def write_set(validated: Any, limits: Any, now: Any) -> Any:
        if validated.width == 41:
            raise error
        return real(validated, limits, now)

    monkeypatch.setattr(service.store, "write_set", write_set)
    created, errors = service.create_many(
        db, user_id, [_upload("good.png", files.png()), _upload("odd.png", files.png(41, 30))]
    )
    assert len(created) == 1
    assert errors == [
        {
            "index": 1,
            "name": "odd.png",
            "error": "the image could not be processed",
            "error_type": "invalid_image",
        }
    ]
    # Nothing of the failed file was recorded.
    assert db.query(Attachment).count() == 1


# 3. Memory and CPU.


def test_large_canvas_is_shrunk_before_any_full_size_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, tuple[int, int]]] = []
    real_transpose = ImageOps.exif_transpose
    real_flatten = store_module._flatten

    def transpose(image: Image.Image, **kw: Any) -> Any:
        seen.append(("transpose", image.size))
        return real_transpose(image, **kw)

    def flatten(image: Image.Image) -> Image.Image:
        seen.append(("flatten", image.size))
        return real_flatten(image)

    monkeypatch.setattr(store_module.ImageOps, "exif_transpose", transpose)
    monkeypatch.setattr(store_module, "_flatten", flatten)
    validated = validate_image(files.big_rgba_png(), LIMITS)
    assert (validated.width, validated.height) == (8000, 5000)
    prepared = store_module.model_picture(validated.image, LIMITS)
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS, prepared=prepared)
    thumb = encode_thumbnail(validated.image, LIMITS, prepared=prepared)
    assert max(llm.width, llm.height) == LIMITS.llm_max_side
    assert max(thumb.width, thumb.height) == LIMITS.thumb_max_side
    assert seen, "the copies go through transpose and flatten"
    # No step after the shrink touches more than the model copy's size.
    assert all(max(size) <= LIMITS.llm_max_side for _step, size in seen), seen


def test_palette_images_are_shrunk_without_a_full_size_conversion() -> None:
    image = Image.new("P", (6000, 3000))
    image.info["transparency"] = 0
    small = store_module._shrink(image, 1024)
    assert max(small.size) == 1024
    assert small.mode == "RGBA"


def test_large_jpeg_is_decoded_at_a_reduced_scale() -> None:
    validated = validate_image(files.jpeg(6000, 4000), LIMITS)
    # The real size is recorded; the decoded picture is a DCT-scaled draft.
    assert (validated.width, validated.height) == (6000, 4000)
    assert validated.image.size[0] < 6000
    assert max(validated.image.size) >= LIMITS.llm_max_side
    llm = encode_llm_copy(validated.image, validated.kind, LIMITS)
    assert (llm.width, llm.height) == (2048, 1365)


def test_jpeg_with_too_many_scans_is_refused() -> None:
    with pytest.raises(UploadError) as info:
        validate_image(files.progressive_jpeg_with_scans(100), LIMITS)
    assert info.value.error_type == "too_complex"
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (9, 9, 9)).save(buffer, format="JPEG", progressive=True)
    assert validate_image(buffer.getvalue(), LIMITS).width == 64


def test_processing_is_bounded_across_threads(
    service: AttachmentService,
    session_factory: sessionmaker[Session],
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = 0
    peak = 0
    guard = threading.Lock()
    real = service_module.validate_image

    def slow_validate(data: bytes, limits: UploadLimits) -> Any:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.05)
            return real(data, limits)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(service_module, "validate_image", slow_validate)

    def worker(index: int) -> None:
        with session_factory() as db:
            service.create_many(db, user_id, [_upload("x.png", files.png(30 + index, 20))])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak <= service_module.MAX_PARALLEL_PROCESSING


# 4. Races between delete, claim, cleanup and dedupe.


def _message(db: Session, user_id: int) -> ChatMessage:
    session = chat_repo.create_session(db, user_id, symbol="RELIANCE", exchange="NSE")
    row = ChatMessage(
        id=str(uuid.uuid4()),
        session_id=session.id,
        seq=1,
        role="user",
        status="complete",
        content="look",
        created_at=NOW,
    )
    db.add(row)
    db.commit()
    return row


def test_delete_after_a_concurrent_claim_is_refused(
    service: AttachmentService,
    db: Session,
    session_factory: sessionmaker[Session],
    user_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created, _ = service.create_many(db, user_id, [_upload("a.png", files.png())])
    attachment_id = created[0]["id"]
    message = _message(db, user_id)
    real = service.get_owned

    def get_then_claim(session: Session, uid: int, aid: Any) -> Attachment:
        row = real(session, uid, aid)
        # Send fires between the read and the delete.
        with session_factory() as other:
            assert service.claim(other, uid, [aid], message.id)
        return row

    monkeypatch.setattr(service, "get_owned", get_then_claim)
    with pytest.raises(UploadError) as info:
        service.delete_unsent(db, user_id, attachment_id)
    assert info.value.status_code == 409
    db.expire_all()
    row = db.get(Attachment, attachment_id)
    assert row is not None and row.message_id == message.id
    assert (tmp_path / "uploads" / row.llm_path).is_file()


def test_cleanup_keeps_a_row_claimed_after_its_select(
    service: AttachmentService,
    db: Session,
    session_factory: sessionmaker[Session],
    user_id: int,
    tmp_path: Path,
) -> None:
    created, _ = service.create_many(db, user_id, [_upload("a.png", files.png())])
    attachment_id = created[0]["id"]
    row = db.get(Attachment, attachment_id)
    assert row is not None
    row.created_at = NOW - timedelta(hours=48)
    db.commit()
    message = _message(db, user_id)
    real_scalars = db.scalars

    def scalars_then_claim(*args: Any, **kwargs: Any) -> Any:
        found = list(real_scalars(*args, **kwargs))
        with session_factory() as other:
            service.claim(other, user_id, [attachment_id], message.id)
        return iter(found)

    db.scalars = scalars_then_claim  # type: ignore[method-assign]
    try:
        removed = service.cleanup_orphans(db)
    finally:
        del db.scalars
    assert removed == 0
    db.expire_all()
    kept = db.get(Attachment, attachment_id)
    assert kept is not None and kept.message_id == message.id
    assert (tmp_path / "uploads" / kept.path).is_file()


def test_dedupe_reuse_waits_for_a_running_file_removal(
    service: AttachmentService,
    db: Session,
    session_factory: sessionmaker[Session],
    user_id: int,
) -> None:
    service.create_many(db, user_id, [_upload("a.png", files.png())])
    finished = threading.Event()

    def reupload() -> None:
        with session_factory() as other:
            created, _ = service.create_many(other, user_id, [_upload("b.png", files.png())])
            assert created[0]["deduplicated"] is True
        finished.set()

    # While a removal holds the files lock, a reuse of those files must wait.
    with service_module._FILES_LOCK:
        thread = threading.Thread(target=reupload)
        thread.start()
        assert not finished.wait(0.3)
    thread.join(5)
    assert finished.is_set()


# 5. Dedupe is per user.


def test_dedupe_never_crosses_users(service: AttachmentService, db: Session, user_id: int) -> None:
    second = users_repo.create(db, "second", "not-a-real-hash")
    db.commit()
    mine, _ = service.create_many(db, user_id, [_upload("a.png", files.png())])
    theirs, _ = service.create_many(db, second.id, [_upload("a.png", files.png())])
    assert theirs[0]["deduplicated"] is False
    a, b = db.get(Attachment, mine[0]["id"]), db.get(Attachment, theirs[0]["id"])
    assert a is not None and b is not None and a.path != b.path
    again, _ = service.create_many(db, second.id, [_upload("a.png", files.png())])
    assert again[0]["deduplicated"] is True


# 6. Unsent uploads are capped.


def test_unsent_uploads_are_capped(service: AttachmentService, db: Session, user_id: int) -> None:
    limits = UploadLimits(max_unsent_mb=1)
    for _ in range(2):
        created, _ = service.create_many(db, user_id, [_upload("a.png", files.png())])
        row = db.get(Attachment, created[0]["id"])
        assert row is not None
        row.bytes = 550_000  # pretend a large screenshot
        db.commit()
    with pytest.raises(UploadError) as info:
        service.create_many(db, user_id, [_upload("c.png", files.png(50, 50))], limits=limits)
    assert info.value.status_code == 413
    assert info.value.error_type == "unsent_quota"
    assert "too many unsent images, send or remove some first" in info.value.message


def test_sent_images_do_not_count_against_the_unsent_cap(
    service: AttachmentService, db: Session, user_id: int
) -> None:
    limits = UploadLimits(max_unsent_mb=1)
    created, _ = service.create_many(db, user_id, [_upload("a.png", files.png())])
    row = db.get(Attachment, created[0]["id"])
    assert row is not None
    row.bytes = 2_000_000
    db.commit()
    assert service.claim(db, user_id, [row.id], _message(db, user_id).id)
    more, errors = service.create_many(
        db, user_id, [_upload("b.png", files.png(9, 9))], limits=limits
    )
    assert errors == [] and len(more) == 1


# 22. HEIC originals are shown through the LLM copy.


def test_heic_display_url_is_the_llm_copy() -> None:
    urls = service_module.urls("abc", "image/heic")
    assert urls["url"] == "/attachments/abc/llm"
    assert urls["original_url"] == "/attachments/abc/original"
    assert service_module.urls("abc", "image/png")["url"] == "/attachments/abc/original"
