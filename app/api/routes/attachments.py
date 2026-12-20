"""Image attachments: upload, edit, delete, and the authenticated file routes.

Every route needs a login; the unsafe methods need the X-CSRF-Token header
(CSRF middleware). Another user's attachment answers exactly like a missing
one (404).

- POST   /api/attachments (multipart): ``files`` (one or more), optional
  ``caption`` (one per file, in order, or a single one for all), and the
  chart links ``symbol``, ``exchange``, ``timeframe``, ``range_from``,
  ``range_to`` (epoch seconds). Answers ``{attachments: [{id, url,
  thumb_url, llm_url, width, height, mime, bytes, sha256, deduplicated,
  caption, ...}], errors: [{index, name, error, error_type}]}``: 201 when at
  least one file was stored, otherwise the status of the first error.
- PATCH  /api/attachments/{id} {caption?, symbol?, exchange?, timeframe?,
  range_from?, range_to?}: the updated attachment.
- DELETE /api/attachments/{id}: only while it was not sent (409 after).
- GET    /api/attachments/limits: the upload limits (``upload_limits``), for
  a composer rendered without them.
- GET    /attachments/{id}/original | /thumb | /llm: the file.

Files are never served from a public folder or by path: the GET routes take
an attachment id, check ownership, and resolve the stored relative path
inside the uploads folder. Responses carry the Content-Type we decided from
the bytes (never SVG), ``X-Content-Type-Options: nosniff`` (app-wide),
``Content-Disposition: inline`` with a generated safe file name,
``Cache-Control: private`` and ``Cross-Origin-Resource-Policy:
same-origin``, so a page on another local port cannot embed the user's
images even though it shares their cookies (same site).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.services.attachments import service_for
from app.services.attachments.limits import load_limits
from app.services.attachments.service import UploadedFile
from app.services.attachments.store import PathEscapeError, mime_for
from app.services.attachments.validate import UploadError

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_PATCH_BYTES: Final = 16 * 1024
# Form fields besides the files: captions and the five links.
MAX_FORM_FIELDS: Final = 64
CLEANUP_INTERVAL_SECONDS: Final = 3600.0
ALLOWED_FETCH_SITES: Final[frozenset[str]] = frozenset({"same-origin", "none"})
FILE_KINDS: Final[frozenset[str]] = frozenset({"original", "thumb", "llm"})
SAFE_EXT: Final[dict[str, str]] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/heic": "heic",
}


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(exc: UploadError) -> JSONResponse:
    return _json({"detail": exc.message, "error_type": exc.error_type}, exc.status_code)


# Lifecycle: unsent uploads older than a day are removed at startup and,
# at most hourly, after an upload.


def _cleanup(app: FastAPI) -> None:
    factory = getattr(app.state, "session_factory", None)
    settings = getattr(app.state, "settings", None)
    if factory is None or settings is None:
        return
    app.state.attachments_cleanup_at = time.monotonic()
    try:
        with factory() as db:
            service_for(app.state).cleanup_orphans(db)
    except Exception:
        logger.exception("Unsent attachments could not be cleaned up")


async def on_startup(app: FastAPI) -> None:
    await asyncio.to_thread(_cleanup, app)


def _maybe_cleanup(app: FastAPI) -> None:
    last = getattr(app.state, "attachments_cleanup_at", None)
    if last is None or time.monotonic() - last > CLEANUP_INTERVAL_SECONDS:
        _cleanup(app)


# Upload.


def _text_field(value: Any) -> str | None:
    return value if isinstance(value, str) else None


@router.post("/api/attachments")
async def upload(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    limits = await asyncio.to_thread(load_limits, db)
    declared = request.headers.get("content-length")
    if declared is None:
        # The body size must be known before it is read: uvicorn holds a
        # request to its Content-Length, so this caps what is buffered.
        return _problem(UploadError("Content-Length is required", "length_required", 411))
    try:
        size = int(declared)
    except ValueError:
        return _problem(UploadError("invalid Content-Length"))
    if size < 0:
        return _problem(UploadError("invalid Content-Length"))
    if size > limits.max_request_bytes:
        return _problem(
            UploadError(
                f"the upload is larger than {limits.max_total_mb:g} MB", "too_large_total", 413
            )
        )
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        return _problem(UploadError("send the images as multipart/form-data", "bad_content_type"))
    try:
        form = await request.form(
            max_files=limits.max_files_per_message + 1, max_fields=MAX_FORM_FIELDS
        )
    except MultiPartException as exc:
        return _problem(UploadError(f"invalid upload: {exc.message}"))
    try:
        files: list[UploadedFile] = []
        oversize: list[int] = []
        for field in ("files", "file"):
            for item in form.getlist(field):
                if not isinstance(item, UploadFile):
                    continue
                # Read one byte past the limit: enough to know it is too big
                # without holding the rest.
                data = await item.read(limits.max_file_bytes + 1)
                if len(data) > limits.max_file_bytes:
                    oversize.append(len(files))
                files.append(UploadedFile(name=item.filename, data=data))
        captions = [_text_field(c) for c in form.getlist("caption")]
        if len(captions) == 1 and len(files) > 1:
            captions = captions * len(files)
        links = {key: _text_field(form.get(key)) for key in _link_keys(form)}
    finally:
        await form.close()

    service = service_for(request.app.state)
    try:
        created, errors = await asyncio.to_thread(
            service.create_many, db, user.id, files, captions=captions, links=links, limits=limits
        )
    except UploadError as exc:
        return _problem(exc)
    await asyncio.to_thread(_maybe_cleanup, request.app)
    if oversize:
        logger.info("Refused %d oversize attachment(s)", len(oversize))
    body = {"attachments": created, "errors": errors}
    if created:
        return _json(body, 201)
    status = 413 if any(e["error_type"] == "too_large" for e in errors) else 400
    if errors and all(e["error_type"] in ("unsupported_type", "heic_unavailable") for e in errors):
        status = 415
    return _json({**body, "detail": errors[0]["error"] if errors else "no file"}, status)


@router.get("/api/attachments/limits")
def get_limits(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """The configured upload limits (login only; the composer mirrors them)."""
    return _json(load_limits(db).model_dump(mode="json"))


def _link_keys(form: Any) -> list[str]:
    return [k for k in ("symbol", "exchange", "timeframe", "range_from", "range_to") if k in form]


# Edit and delete.


@router.patch("/api/attachments/{attachment_id}")
async def patch_attachment(
    attachment_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_PATCH_BYTES:
        return _problem(UploadError("request body is too large", "too_large", 413))
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_PATCH_BYTES:
            return _problem(UploadError("request body is too large", "too_large", 413))
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _problem(UploadError("body must be JSON"))
    if not isinstance(body, dict):
        return _problem(UploadError("body must be a JSON object"))
    service = service_for(request.app.state)
    try:
        updated = service.update(db, user.id, attachment_id, body)
    except UploadError as exc:
        return _problem(exc)
    return _json(updated)


@router.delete("/api/attachments/{attachment_id}")
def delete_attachment(
    attachment_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    service = service_for(request.app.state)
    try:
        service.delete_unsent(db, user.id, attachment_id)
    except UploadError as exc:
        return _problem(exc)
    return _json({"deleted": True, "id": attachment_id})


# Files.


def _not_found() -> Response:
    return Response("Not found", status_code=404, media_type="text/plain", headers=NO_STORE)


@router.get("/attachments/{attachment_id}/{kind}")
def get_file(
    attachment_id: str,
    kind: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    site = request.headers.get("sec-fetch-site")
    if site is not None and site.lower() not in ALLOWED_FETCH_SITES:
        return Response("Cross-site request refused", status_code=403, media_type="text/plain")
    if kind not in FILE_KINDS:
        return _not_found()
    service = service_for(request.app.state)
    try:
        row = service.get_owned(db, user.id, attachment_id)
    except UploadError:
        return _not_found()
    relative = {"original": row.path, "thumb": row.thumbnail_path, "llm": row.llm_path}[kind]
    # The original's type was decided from its bytes at upload; the copies
    # are files we encoded ourselves. Neither can be SVG or HTML.
    media_type = row.mime if kind == "original" else mime_for(relative)
    ext = SAFE_EXT.get(media_type)
    if ext is None:
        return _not_found()
    try:
        path = service.store.resolve(relative)
    except PathEscapeError:
        logger.warning("Attachment %s has an invalid stored path", row.id)
        return _not_found()
    if not path.is_file():
        return _not_found()
    suffix = "" if kind == "original" else f"-{kind}"
    return FileResponse(
        path,
        media_type=media_type,
        filename=f"image-{row.id[:8]}{suffix}.{ext}",
        content_disposition_type="inline",
        headers={
            "Cache-Control": "private, max-age=86400",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )
