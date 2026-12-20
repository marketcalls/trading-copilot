"""Settings panels for image upload limits and lesson capture.

Routes:
    POST /settings/uploads   save ``upload_limits`` (app_settings)
    POST /settings/lessons   save ``lesson_capture`` (app_settings)

Both panels sit on the General tab of /settings (settings/index.html
includes settings/_limits.html once per panel). Each field shows its allowed
range, read from the pydantic model, so the ceilings in
app/services/attachments/limits.py and app/services/lessons/settings.py are
the only source. A POST is validated as a whole: on an error nothing is
saved and the HTMX response re-renders the panel with the messages; a plain
form post flashes them and redirects back.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_current_user, get_db
from app.core.flash import flash
from app.db.models import User
from app.services.attachments.limits import UploadLimits, load_limits, save_limits
from app.services.lessons.settings import (
    LessonCaptureSettings,
    load_capture_settings,
    save_capture_settings,
)
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}
MAX_FIELD_CHARS = 32


@dataclass(frozen=True, slots=True)
class Panel:
    """One settings panel: its fields (name, label, help) and how it is stored."""

    key: str
    title: str
    intro: str
    action: str
    model: type[BaseModel]
    fields: tuple[tuple[str, str, str], ...]
    load: Callable[[Session], BaseModel]
    save: Callable[[Session, Mapping[str, Any]], BaseModel]


UPLOADS = Panel(
    key="uploads",
    title="Image uploads",
    intro="Limits of images attached in the chat. The server checks every image against "
    "them; the composer mirrors them so a file that is too large is refused before it "
    "is sent.",
    action="/settings/uploads",
    model=UploadLimits,
    fields=(
        ("max_file_mb", "Largest image (MB)", "One file, as uploaded."),
        ("max_files_per_message", "Images per message", "Each image is sent to the model."),
        ("max_total_mb", "All images of one message (MB)", "Their sizes added up."),
        ("max_pixels", "Largest image (pixels)", "Width times height; guards against bombs."),
        ("llm_max_side", "Model copy, longest side (px)", "Larger images are scaled down."),
        ("thumb_max_side", "Thumbnail, longest side (px)", "The preview in the chat."),
        ("llm_jpeg_quality", "Model copy JPEG quality", "For photos; PNG stays PNG."),
        ("orphan_hours", "Keep unsent uploads (hours)", "Then the cleanup removes them."),
        ("max_unsent_mb", "Unsent uploads in all (MB)", "Uploads waiting to be sent."),
    ),
    load=load_limits,
    save=save_limits,
)

LESSONS = Panel(
    key="lessons",
    title="Lesson capture",
    intro="How corrections, chat explanations and Teach mode notes are grouped into "
    "lessons.",
    action="/settings/lessons",
    model=LessonCaptureSettings,
    fields=(
        ("window_seconds", "Grouping window (seconds)", "Corrections of one drawing join."),
        ("group_by_agent_message", "Group by agent answer", "Drawings of one answer share one."),
        (
            "explanation_window_seconds",
            "Explanation window (seconds)",
            "A message this close to a correction can explain it.",
        ),
        ("teach_window_seconds", "Teach mode window (seconds)", "Extends a concept being taught."),
        ("capture_accepts", "Capture accepts", "An accept confirms the agent was right."),
        ("max_explanation_chars", "Longest explanation (characters)", "Longer text is cut."),
    ),
    load=load_capture_settings,
    save=save_capture_settings,
)

PANELS: tuple[Panel, ...] = (UPLOADS, LESSONS)


def _is_bool(panel: Panel, name: str) -> bool:
    return panel.model.model_fields[name].annotation is bool


def _bounds(panel: Panel, name: str) -> str:
    """The allowed range of a numeric field, as text ("1 to 50")."""
    low = high = None
    for item in panel.model.model_fields[name].metadata:
        low = getattr(item, "ge", None) if getattr(item, "ge", None) is not None else low
        if getattr(item, "gt", None) is not None:
            low = f"more than {item.gt:g}"
        high = getattr(item, "le", None) if getattr(item, "le", None) is not None else high
    parts = []
    if low is not None:
        parts.append(low if isinstance(low, str) else f"at least {low:,}")
    if high is not None:
        parts.append(f"at most {high:,}")
    return ", ".join(parts)


def panel_context(
    db: Session,
    panel: Panel,
    *,
    form: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """What settings/_limits.html renders for one panel."""
    saved = panel.load(db).model_dump()
    fields = []
    for name, label, hint in panel.fields:
        boolean = _is_bool(panel, name)
        value = form[name] if form is not None and name in form else saved[name]
        fields.append(
            {
                "name": name,
                "label": label,
                "hint": hint,
                "bool": boolean,
                "value": value if boolean else str(value),
                "bounds": "" if boolean else _bounds(panel, name),
                "error": (errors or {}).get(name),
            }
        )
    return {
        "key": panel.key,
        "title": panel.title,
        "intro": panel.intro,
        "action": panel.action,
        "fields": fields,
        "form_error": (errors or {}).get("form"),
    }


def panels_context(db: Session) -> dict[str, Any]:
    """Both panels for the full settings page."""
    return {"limit_panels": [panel_context(db, p) for p in PANELS]}


def _errors(exc: ValidationError) -> dict[str, str]:
    found: dict[str, str] = {}
    for err in exc.errors(include_url=False, include_input=False):
        loc = err.get("loc", ())
        key = str(loc[0]) if loc else "form"
        message = str(err.get("msg", "Invalid value")).removeprefix("Value error, ")
        found.setdefault(key, message[:1].upper() + message[1:])
    return found


async def _save(request: Request, db: Session, panel: Panel) -> Response:
    submitted = await request.form()
    form: dict[str, Any] = {}
    changes: dict[str, Any] = {}
    for name, _label, _hint in panel.fields:
        if _is_bool(panel, name):
            # An unchecked box is not posted at all.
            changes[name] = submitted.get(name) in ("1", "on", "true")
            form[name] = changes[name]
        else:
            text = str(submitted.get(name) or "").strip()[:MAX_FIELD_CHARS]
            form[name] = text
            changes[name] = text
    htmx = request.headers.get("hx-request") == "true"
    try:
        panel.save(db, changes)
    except ValidationError as exc:
        db.rollback()
        errors = _errors(exc)
        if htmx:
            context = {
                "panel": panel_context(db, panel, form=form, errors=errors),
                "oob_messages": [
                    {
                        "level": "error",
                        "message": f"{panel.title} not saved. Fix the highlighted fields.",
                    }
                ],
            }
            return render(
                request, "settings/_limits.html", context, status_code=400, headers=NO_STORE
            )
        summary = "; ".join(f"{k}: {v}" for k, v in errors.items())
        flash(request.session, f"{panel.title} not saved: {summary}", "error")
        return RedirectResponse("/settings?tab=general", status_code=303)
    logger.info("Settings %s updated", panel.key)
    if htmx:
        context = {
            "panel": panel_context(db, panel),
            "oob_messages": [{"level": "success", "message": f"{panel.title} saved."}],
        }
        return render(request, "settings/_limits.html", context, headers=NO_STORE)
    flash(request.session, f"{panel.title} saved.", "success")
    return RedirectResponse("/settings?tab=general", status_code=303)


@router.post("/settings/uploads")
async def save_uploads(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the image upload limits (validated as a whole)."""
    return await _save(request, db, UPLOADS)


@router.post("/settings/lessons")
async def save_lessons(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the lesson capture settings (validated as a whole)."""
    return await _save(request, db, LESSONS)
