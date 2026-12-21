"""JSON API of the Skills library: versions, decisions, rollback, on/off, export and import.

Every route needs a login; unsafe methods need the X-CSRF-Token header (the
app-wide CSRF middleware). Errors are ``{detail, error_type}``, the shape the
Learning page's API client reads too.

- GET  /api/skills: ``{skills: [...]}``.
- GET  /api/skills/{id}: one skill with every version, its examples and test runs.
- GET  /api/skills/{id}/diff?from=&to=: what changed between two versions.
- POST /api/skills/{id}/versions/{v}/approve {reason?}: needs a finished replay
  test of that version; the answer carries the pass rate (a low one is
  shown, not blocked).
- POST /api/skills/{id}/versions/{v}/reject {reason}: the reason is required.
- POST /api/skills/{id}/rollback {version}: an earlier approved version becomes
  current again.
- POST /api/skills/{id}/enable and /disable.
- POST /api/skills/{id}/versions {from_version?, tool_params?, steps?,
  description?, title?, allowed_tools?, change_summary?}: a new draft version
  edited in the app from an earlier one (default: the current, else the
  latest), keeping its examples. It needs a replay test and an approval like
  any other version.
- GET  /api/skills/{id}/export?version=: the SKILL.md bundle as a zip.
- POST /api/skills/import: a zip (multipart field ``file``, or the raw body as
  application/zip), size-limited and validated; it lands as a draft.
- POST /api/learning/proposals/{id}/to-skill {}: a Phase 7 skill_draft
  proposal becomes a skill draft.

The replay test route and the Skill-builder run live in their own modules.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from app.api.deps import get_app_settings, get_current_user, get_db
from app.config import Settings
from app.db.models import User
from app.services.skills import markdown as md
from app.services.skills import service
from app.services.skills.markdown import SkillBundleError
from app.services.skills.model import SkillSpecError
from app.services.skills.service import SkillNotFoundError, SkillStateError

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 16 * 1024
# The zip itself plus room for the multipart envelope.
MAX_IMPORT_REQUEST_BYTES: Final = md.MAX_ZIP_BYTES + 16 * 1024
_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_VERSION: Final = 100_000


class BodyError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, error_type: str = "invalid_request") -> JSONResponse:
    return _json({"detail": message, "error_type": error_type}, status_code)


def _not_found(what: str = "skill") -> JSONResponse:
    return _problem(f"{what} not found", 404, "not_found")


def _valid_id(value: str) -> str | None:
    return value if _ID.match(value or "") else None


def _valid_version(value: int) -> bool:
    return 1 <= value <= MAX_VERSION


async def _read_json(request: Request) -> dict[str, Any]:
    """A small JSON object body (or nothing), size-checked before and while reading."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise BodyError("invalid Content-Length")
        if int(declared) > MAX_BODY_BYTES:
            raise BodyError("request body is too large", 413)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise BodyError("request body is too large", 413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise BodyError("body must be JSON") from None
    if not isinstance(body, dict):
        raise BodyError("body must be a JSON object")
    return body


def _guarded(action: Callable[[], Any], what: str = "skill") -> Any:
    """Run a service call and map its typed errors to HTTP answers.

    Service messages are written for the user and never echo input values,
    so they pass through; anything unexpected is logged and answered with a
    generic text.
    """
    try:
        return action()
    except SkillNotFoundError as exc:
        return _not_found(str(exc).removesuffix(" not found") or what)
    except SkillStateError as exc:
        return _problem(str(exc), 409, "conflict")
    except SkillBundleError as exc:
        return _problem(str(exc), 422, "invalid_bundle")
    except SkillSpecError as exc:
        return _problem(str(exc), 422, "invalid_content")


def _result(value: Any, status_code: int = 200) -> Response:
    return value if isinstance(value, Response) else _json(value, status_code)


# Reading.


@router.get("/api/skills")
def list_skills(
    enabled: bool | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return _json({"skills": service.list_skills(db, enabled_only=bool(enabled))})


@router.get("/api/skills/{skill_id}")
def get_skill(
    skill_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()
    return _result(_guarded(lambda: service.get(db, skill_id)))


@router.get("/api/skills/{skill_id}/diff")
def diff_versions(
    skill_id: str,
    from_version: int = Query(alias="from", ge=1, le=MAX_VERSION),
    to_version: int = Query(alias="to", ge=1, le=MAX_VERSION),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()
    return _result(_guarded(lambda: service.diff(db, skill_id, from_version, to_version)))


# Decisions.


@router.post("/api/skills/{skill_id}/versions/{version}/approve")
async def approve_version(
    skill_id: str,
    version: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(skill_id) is None or not _valid_version(version):
        return _not_found()
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return _problem("reason must be a text", 422, "invalid_content")
    data_dir = settings.resolved_data_dir
    return _result(
        _guarded(lambda: service.approve(db, skill_id, version, reason=reason, data_dir=data_dir))
    )


@router.post("/api/skills/{skill_id}/versions/{version}/reject")
async def reject_version(
    skill_id: str,
    version: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(skill_id) is None or not _valid_version(version):
        return _not_found()
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return _problem("give a reason for rejecting it", 422, "invalid_content")
    return _result(_guarded(lambda: service.reject(db, skill_id, version, reason)))


@router.post("/api/skills/{skill_id}/rollback")
async def rollback_skill(
    skill_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    version = body.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or not _valid_version(version):
        return _problem("version must be a version number", 422, "invalid_content")
    data_dir = settings.resolved_data_dir
    return _result(_guarded(lambda: service.rollback(db, skill_id, version, data_dir=data_dir)))


@router.post("/api/skills/{skill_id}/versions")
async def edit_skill_version(
    skill_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    from_version = body.pop("from_version", None)
    if from_version is not None and (
        isinstance(from_version, bool)
        or not isinstance(from_version, int)
        or not _valid_version(from_version)
    ):
        return _problem("from_version must be a version number", 422, "invalid_content")
    summary = body.pop("change_summary", None)
    if summary is not None and not isinstance(summary, str):
        return _problem("change_summary must be a text", 422, "invalid_content")

    def run() -> dict[str, Any]:
        row = service.edit_version(
            db,
            skill_id,
            body,
            user_id=user.id,
            from_version=from_version,
            change_summary=summary,
        )
        return {
            "skill": service.to_dict(db, service.get_skill(db, row.skill_id)),
            "version": service.version_dict(db, row),
        }

    return _result(_guarded(run), 201)


async def _toggle(skill_id: str, request: Request, db: Session, on: bool) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()
    try:
        await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    return _result(_guarded(lambda: service.set_enabled(db, skill_id, on)))


@router.post("/api/skills/{skill_id}/enable")
async def enable_skill(
    skill_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _toggle(skill_id, request, db, True)


@router.post("/api/skills/{skill_id}/disable")
async def disable_skill(
    skill_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _toggle(skill_id, request, db, False)


# Export and import.


@router.get("/api/skills/{skill_id}/export")
def export_skill(
    skill_id: str,
    version: int | None = Query(default=None, ge=1, le=MAX_VERSION),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(skill_id) is None:
        return _not_found()

    def build() -> tuple[str, bytes]:
        skill = service.get_skill(db, skill_id)
        return skill.name, md.to_zip(service.bundle(db, skill, version))

    result = _guarded(build)
    if isinstance(result, Response):
        return result
    name, payload = result
    # The name is a validated slug (lower-case letters, digits, hyphens),
    # so it is safe inside the header as is.
    return Response(
        payload,
        media_type="application/zip",
        headers={**NO_STORE, "Content-Disposition": f'attachment; filename="{name}.zip"'},
    )


async def _read_upload(request: Request) -> bytes:
    """The uploaded zip's bytes, capped before and while reading; raises BodyError."""
    declared = request.headers.get("content-length")
    if declared is None:
        raise BodyError("Content-Length is required", 411)
    if not declared.isdigit():
        raise BodyError("invalid Content-Length")
    if int(declared) > MAX_IMPORT_REQUEST_BYTES:
        raise BodyError(f"the zip is larger than {md.MAX_ZIP_BYTES // 1024} KB", 413)
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        try:
            form = await request.form(max_files=2, max_fields=4)
        except MultiPartException as exc:
            raise BodyError(f"invalid upload: {exc.message}") from None
        try:
            item = form.get("file")
            if not isinstance(item, UploadFile):
                raise BodyError("attach the skill zip as the 'file' field")
            data = await item.read(md.MAX_ZIP_BYTES + 1)
        finally:
            await form.close()
    elif content_type.split(";")[0].strip() in ("application/zip", "application/octet-stream"):
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > md.MAX_ZIP_BYTES:
                raise BodyError(f"the zip is larger than {md.MAX_ZIP_BYTES // 1024} KB", 413)
            chunks.append(chunk)
        data = b"".join(chunks)
    else:
        raise BodyError("send the skill as a zip (multipart field 'file' or application/zip)")
    if len(data) > md.MAX_ZIP_BYTES:
        raise BodyError(f"the zip is larger than {md.MAX_ZIP_BYTES // 1024} KB", 413)
    if not data:
        raise BodyError("the upload is empty")
    return data


@router.post("/api/skills/import")
async def import_skill(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        data = await _read_upload(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)

    def run() -> dict[str, Any]:
        row = service.import_bundle(db, data, user_id=user.id)
        return {
            "skill": service.to_dict(db, service.get_skill(db, row.skill_id)),
            "version": service.version_dict(db, row),
        }

    # Unzipping, YAML parsing and validation are synchronous CPU work: off the
    # event loop, so one hostile bundle cannot stall chat streams and pages.
    return _result(await run_in_threadpool(_guarded, run), 201)


# Phase 7 proposals.


@router.post("/api/learning/proposals/{proposal_id}/to-skill")
async def proposal_to_skill(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    try:
        await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)

    def run() -> dict[str, Any]:
        row = service.from_proposal(db, proposal_id, user_id=user.id)
        return {
            "skill": service.to_dict(db, service.get_skill(db, row.skill_id)),
            "version": service.version_dict(db, row),
        }

    return _result(_guarded(run, "proposal"), 201)
