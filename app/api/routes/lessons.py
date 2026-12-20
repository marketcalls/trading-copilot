"""Lessons pages and JSON API, and the Teach mode toggle of a chat.

Pages (HTML, HTMX forms):

- GET  /lessons: the list (filters ``status``, ``important``, ``teach``).
- GET  /lessons/{id}: one lesson: context, what the agent did, each
  correction with its diff table, the explanation, images (authenticated
  thumbnail URLs only) with the agent's reading.
- POST /lessons/{id}/edit: title, explanation, status, important (form).
- POST /lessons/{id}/delete: delete, then back to the list.

JSON API:

- GET    /api/lessons: ``{lessons: [...], total}`` (same filters, plus
  ``limit``/``offset``).
- GET    /api/lessons/{id}: the detail (items, diffs, attachments).
- PATCH  /api/lessons/{id} {title?, explanation?, important?, status?}.
- DELETE /api/lessons/{id}: 204.
- POST   /api/chat/sessions/{id}/teach {on: bool}: ``{session_id, teach_mode}``.

Every route needs a login; unsafe methods need the X-CSRF-Token header (the
app-wide CSRF middleware). A lesson or chat of another user is a 404.

Registered in app/api/routes/__init__.py like every feature module, so the
login and CSRF inventories in the tests cover each route.
"""

from __future__ import annotations

import json
from typing import Any, Final

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.flash import flash
from app.db.base import utcnow
from app.db.models import User
from app.db.models.lesson import LESSON_STATUSES
from app.db.repositories import chat as chat_repo
from app.services.chart.geometry import time_label
from app.services.lessons import service
from app.services.lessons.service import LessonNotFoundError, LessonValidationError
from app.templating import render

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 64 * 1024
PAGE_SIZE: Final = 50


class BodyError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, error_type: str = "invalid_request") -> JSONResponse:
    return _json({"detail": message, "error_type": error_type}, status_code)


async def _read_json(request: Request) -> dict[str, Any]:
    """A small JSON object body, size-checked before and while reading."""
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
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise BodyError("body must be JSON") from None
    if not isinstance(body, dict):
        raise BodyError("body must be a JSON object")
    return body


def _flag(value: str | None) -> bool | None:
    """A tri-state query flag: "1"/"true" or "0"/"false"; anything else is no filter."""
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return None


def _status(value: str | None) -> str | None:
    return value if value in LESSON_STATUSES else None


# Pages.


@router.get("/lessons", response_class=HTMLResponse)
def lessons_page(
    request: Request,
    status: str | None = Query(None, max_length=16),
    important: str | None = Query(None, max_length=8),
    teach: str | None = Query(None, max_length=8),
    page: int = Query(1, ge=1, le=10_000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    filters = {"status": _status(status), "important": _flag(important), "teach": _flag(teach)}
    listing = service.list_lessons(
        db, user.id, **filters, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE
    )
    return render(
        request,
        "lessons.html",
        {
            "lessons": listing["lessons"],
            "total": listing["total"],
            "filters": filters,
            "statuses": LESSON_STATUSES,
            "page": page,
            "pages": max(1, -(-listing["total"] // PAGE_SIZE)),
        },
        headers=NO_STORE,
        active_nav="lessons",
    )


def _detail_context(lesson: dict[str, Any], error: str | None = None) -> dict[str, Any]:
    return {
        "lesson": lesson,
        "statuses": LESSON_STATUSES,
        "error": error,
        "time_label": _time_label,
    }


def _time_label(value: Any) -> str:
    """IST label of an anchor time for the point tables ("" when not a time)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return time_label(int(value))


@router.get("/lessons/{lesson_id}", response_class=HTMLResponse)
def lesson_page(
    lesson_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        lesson = service.get_lesson(db, user.id, lesson_id)
    except LessonNotFoundError:
        return render(
            request,
            "lesson_detail.html",
            {"lesson": None, "statuses": LESSON_STATUSES},
            status_code=404,
            headers=NO_STORE,
            active_nav="lessons",
        )
    return render(
        request,
        "lesson_detail.html",
        _detail_context(lesson),
        headers=NO_STORE,
        active_nav="lessons",
    )


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


@router.post("/lessons/{lesson_id}/edit", response_class=HTMLResponse)
def edit_lesson_form(
    lesson_id: str,
    request: Request,
    title: str = Form(..., max_length=400),
    explanation: str = Form("", max_length=9000),
    status: str = Form("open", max_length=16),
    important: str | None = Form(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    changes = {
        "title": title,
        "explanation": explanation,
        "status": status,
        "important": _flag(important) is True,
    }
    try:
        lesson = service.update_lesson(db, user.id, lesson_id, changes)
    except LessonNotFoundError:
        return HTMLResponse("Lesson not found.", status_code=404, headers=NO_STORE)
    except LessonValidationError as exc:
        current = service.get_lesson(db, user.id, lesson_id)
        return render(
            request,
            "partials/lessons/_lesson_form.html",
            _detail_context(current, error=str(exc)),
            status_code=400,
            headers=NO_STORE,
        )
    if not _is_htmx(request):
        flash(request.session, "Lesson saved.", "success")
        return RedirectResponse(f"/lessons/{lesson['id']}", status_code=303)
    return render(
        request,
        "partials/lessons/_lesson_form.html",
        {**_detail_context(lesson), "saved": True},
        headers=NO_STORE,
    )


@router.post("/lessons/{lesson_id}/delete")
def delete_lesson_form(
    lesson_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        service.delete_lesson(db, user.id, lesson_id)
    except LessonNotFoundError:
        return HTMLResponse("Lesson not found.", status_code=404, headers=NO_STORE)
    flash(request.session, "Lesson deleted.", "success")
    if _is_htmx(request):
        return Response(status_code=204, headers={"HX-Redirect": "/lessons"})
    return RedirectResponse("/lessons", status_code=303)


# JSON API.


@router.get("/api/lessons")
def api_list_lessons(
    status: str | None = Query(None, max_length=16),
    important: str | None = Query(None, max_length=8),
    teach: str | None = Query(None, max_length=8),
    symbol: str | None = Query(None, max_length=64),
    limit: int = Query(PAGE_SIZE, ge=1, le=service.MAX_LIST),
    offset: int = Query(0, ge=0, le=1_000_000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        listing = service.list_lessons(
            db,
            user.id,
            status=status or None,
            important=_flag(important),
            teach=_flag(teach),
            symbol=symbol,
            limit=limit,
            offset=offset,
        )
    except LessonValidationError as exc:
        return _problem(str(exc), 400)
    return _json(listing)


@router.get("/api/lessons/{lesson_id}")
def api_get_lesson(
    lesson_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        return _json(service.get_lesson(db, user.id, lesson_id))
    except LessonNotFoundError:
        return _problem("lesson not found", 404, "not_found")


@router.patch("/api/lessons/{lesson_id}")
async def api_update_lesson(
    lesson_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        body = await _read_json(request)
        return _json(service.update_lesson(db, user.id, lesson_id, body))
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    except LessonNotFoundError:
        return _problem("lesson not found", 404, "not_found")
    except LessonValidationError as exc:
        return _problem(str(exc), 400)


@router.delete("/api/lessons/{lesson_id}")
def api_delete_lesson(
    lesson_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        service.delete_lesson(db, user.id, lesson_id)
    except LessonNotFoundError:
        return _problem("lesson not found", 404, "not_found")
    return Response(status_code=204, headers=NO_STORE)


# Teach mode.


@router.post("/api/chat/sessions/{session_id}/teach")
async def set_teach_mode(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Turn Teach mode on or off for one chat (stored on the session)."""
    session = chat_repo.get_session(db, user.id, session_id)
    if session is None:
        return _problem("chat not found", 404, "not_found")
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    on = body.get("on")
    if not isinstance(on, bool):
        return _problem("on must be true or false", 400)
    session.teach_mode = on
    session.updated_at = utcnow()
    db.commit()
    return _json({"session_id": session.id, "teach_mode": bool(session.teach_mode)})
