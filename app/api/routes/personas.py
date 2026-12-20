"""Personas (Phase 9): the settings page, its HTMX actions, the JSON API, the chat picker.

Page (HTML, behind login; POSTs carry the CSRF token as a form field or the
X-CSRF-Token header HTMX adds):

- GET  /personas?edit=<id>|new: the list, the editor and the knowledge
  scoped to the persona being edited.
- POST /personas/save: create (no id) or update (id) from the form; an
  HTMX request gets the page body back (400 with field errors when the
  form does not validate), a plain post a redirect with a flash.
- POST /personas/{id}/default, POST /personas/{id}/delete.
- POST /personas/{id}/scope {kind, item_id, action=add|remove}: scope a best
  practice, memory or skill to this persona, or share it again.

JSON API (every route needs a login; unsafe methods need the CSRF header):

- GET    /api/personas: ``{personas: [...], default_id}``.
- POST   /api/personas: create (201); ``{make_default: true}`` makes it the default.
- GET    /api/personas/{id}: one persona with ``instructions`` (what the
  agents are told, empty for a plain persona) and ``scoped`` counts.
- PATCH  /api/personas/{id}: replace its fields (the same validation).
- DELETE /api/personas/{id}: not the default, not the last one; chats that
  used it go back to the default. While knowledge is scoped to it the
  delete is refused (409) unless ``?share_scoped=true`` chooses to share
  that knowledge with every persona (the page's "Delete and share").
- POST   /api/personas/{id}/default.
- PUT    /api/personas/scope {kind, item_id, persona_id|null}.
- PUT    /api/chat/sessions/{id}/persona {persona_id|null}: the chat picker.

All text is validated and cleaned by app/services/personas/model.py and
escaped by Jinja on the way out.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_current_user, get_db
from app.config import Settings
from app.core.flash import flash
from app.db.models import User
from app.services.personas import active, crud, scoping
from app.services.personas import model as persona_model
from app.services.personas.render import persona_instructions
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 64 * 1024
FORM_FIELDS: Final[tuple[str, ...]] = (
    "name",
    "role",
    "tone",
    "verbosity",
    "risk_stance",
    "markets",
    "styles",
    "always_rules",
    "never_rules",
    "output_format",
)
# Characters kept of one submitted form field (the model's limits are lower;
# this only stops an oversized post from being processed at all).
MAX_FORM_CHARS: Final = 4000


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, fields: dict[str, str] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"detail": message}
    if fields:
        body["fields"] = fields
    return _json(body, status_code)


async def _read_json(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise crud.PersonaError("request body too large", status=413)
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise crud.PersonaError("body must be JSON") from exc
    if not isinstance(body, dict):
        raise crud.PersonaError("body must be a JSON object")
    return body


def _memory_store(settings: Settings) -> Any:
    """Agno's memory store, or None when it cannot be opened (memories then stay unlisted)."""
    try:
        from app.services.learning.memory_store import memory_store_for

        return memory_store_for(settings.resolved_data_dir)
    except Exception:
        logger.warning("The memory store could not be opened for the Personas page")
        return None


def persona_payload(db: Session, row: Any) -> dict[str, Any]:
    """The API's view of one persona: its fields, what the agents are told, scoped counts."""
    return {
        **crud.to_dict(row),
        "instructions": "\n\n".join(persona_instructions(row)),
        "scoped": crud.scoped_counts(db, row.id),
    }


# The page.


def _form_values(row: Any | None) -> dict[str, Any]:
    """The editor's field values for a stored persona (or a new one)."""
    if row is None:
        return {
            "id": "",
            "name": "",
            "role": "",
            "tone": "neutral",
            "verbosity": "balanced",
            "risk_stance": "balanced",
            "markets": "",
            "styles": "",
            "always_rules": "",
            "never_rules": "",
            "output_format": "structured_brief",
        }
    data = crud.to_dict(row)
    return {
        "id": data["id"],
        "name": data["name"],
        "role": data["role"],
        "tone": data["tone"],
        "verbosity": data["verbosity"],
        "risk_stance": data["risk_stance"],
        "markets": "\n".join(data["focus"]["markets"]),
        "styles": "\n".join(data["focus"]["styles"]),
        "always_rules": "\n".join(data["always_rules"]),
        "never_rules": "\n".join(data["never_rules"]),
        "output_format": data["output_format"],
    }


def _summary(row: Any, scoped: dict[str, int] | None = None) -> dict[str, Any]:
    data = crud.to_dict(row)
    # What deleting it would share with every persona (the list shows it).
    counts = scoped or {}
    data["scoped_total"] = sum(counts.values())
    data["scoped_text"] = crud.describe_counts(counts)
    data["tone_label"] = persona_model.TONE_LABELS.get(data["tone"], data["tone"])
    data["verbosity_label"] = persona_model.VERBOSITY_LABELS.get(
        data["verbosity"], data["verbosity"]
    ).split(" (")[0]
    data["risk_label"] = persona_model.RISK_LABELS.get(data["risk_stance"], data["risk_stance"])
    data["format_label"] = persona_model.FORMAT_LABELS.get(
        data["output_format"], data["output_format"]
    )
    data["rules_count"] = len(data["always_rules"]) + len(data["never_rules"])
    return data


def page_context(
    db: Session,
    settings: Settings,
    *,
    edit: str | None,
    form: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Everything templates/personas.html and partials/personas/_body.html render."""
    rows = crud.list_personas(db)
    editing = None
    if edit and edit != "new":
        editing = crud.get_persona(db, edit)
    if editing is None and edit != "new" and form is None:
        editing = next((r for r in rows if r.is_default), rows[0] if rows else None)
    values = form if form is not None else _form_values(editing)
    preview = "\n\n".join(persona_instructions(editing)) if editing is not None else ""
    items: list[dict[str, Any]] = []
    if editing is not None:
        items = scoping.items(db, memory_store=_memory_store(settings))
    names = {r.id: r.name for r in rows}
    for item in items:
        item["scope_name"] = names.get(item["scope"]) if item["scope"] else None
    return {
        "personas": [_summary(r, crud.scoped_counts(db, r.id)) for r in rows],
        "editing": _summary(editing) if editing is not None else None,
        "form": values,
        "errors": errors or {},
        "preview": preview,
        "scoped_items": [i for i in items if editing is not None and i["scope"] == editing.id],
        "scope_options": [i for i in items if editing is not None and i["scope"] != editing.id],
        "choices": {
            "tone": persona_model.TONE_LABELS,
            "verbosity": persona_model.VERBOSITY_LABELS,
            "risk_stance": persona_model.RISK_LABELS,
            "output_format": persona_model.FORMAT_LABELS,
        },
        "suggestions": {
            "markets": persona_model.MARKET_SUGGESTIONS,
            "styles": persona_model.STYLE_SUGGESTIONS,
        },
        "limits": {
            "name": persona_model.MAX_NAME,
            "role": persona_model.MAX_ROLE,
            "rules": persona_model.MAX_RULES,
            "rule_chars": persona_model.MAX_RULE_CHARS,
            "focus": persona_model.MAX_FOCUS_ITEMS,
        },
    }


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _body_response(
    request: Request,
    db: Session,
    settings: Settings,
    *,
    edit: str | None,
    message: tuple[str, str] | None = None,
    form: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    """The page body for HTMX (with an out-of-band flash), or a redirect for a plain post."""
    if not _is_htmx(request):
        if message is not None:
            flash(request.session, message[1], message[0])
        target = f"/personas?edit={edit}" if edit else "/personas"
        return RedirectResponse(target, status_code=303)
    context = page_context(db, settings, edit=edit, form=form, errors=errors)
    if message is not None:
        context["oob_messages"] = [{"level": message[0], "message": message[1]}]
    return render(
        request,
        "partials/personas/_body.html",
        context,
        status_code=status_code,
        headers=NO_STORE,
    )


@router.get("/personas")
def personas_page(
    request: Request,
    edit: str | None = Query(default=None, max_length=36),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    context = page_context(db, settings, edit=edit)
    return render(request, "personas.html", context, headers=NO_STORE, active_nav="personas")


@router.post("/personas/save")
async def save_persona_form(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    submitted = await request.form()
    persona_id = str(submitted.get("id") or "").strip()[:36] or None
    form = {name: str(submitted.get(name) or "")[:MAX_FORM_CHARS] for name in FORM_FIELDS}
    try:
        data = persona_model.PersonaIn.model_validate(form)
        if persona_id:
            row = crud.update_persona(db, persona_id, data)
            verb = "saved"
        else:
            row = crud.create_persona(db, data)
            verb = "created"
    except ValidationError as exc:
        db.rollback()
        return _body_response(
            request,
            db,
            settings,
            edit=persona_id or "new",
            message=("error", "Persona not saved. Fix the highlighted fields."),
            form={**form, "id": persona_id or ""},
            errors=persona_model.error_messages(exc),
            status_code=400,
        )
    except crud.PersonaError as exc:
        db.rollback()
        if exc.status == 404:
            return _body_response(request, db, settings, edit=None, message=("error", exc.message))
        return _body_response(
            request,
            db,
            settings,
            edit=persona_id or "new",
            message=("error", f"Persona not saved: {exc.message}."),
            form={**form, "id": persona_id or ""},
            errors={exc.field or "form": exc.message},
            status_code=400,
        )
    logger.info("Persona %s %s", row.id, verb)
    return _body_response(
        request, db, settings, edit=row.id, message=("success", f"Persona '{row.name}' {verb}.")
    )


@router.post("/personas/{persona_id}/default")
def make_default_form(
    persona_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    try:
        row = crud.set_default(db, persona_id)
    except crud.PersonaError as exc:
        return _body_response(request, db, settings, edit=None, message=("error", exc.message))
    return _body_response(
        request,
        db,
        settings,
        edit=row.id,
        message=("success", f"'{row.name}' is now the default persona for new chats."),
    )


def _delete_message(name: str, result: crud.DeleteResult) -> str:
    parts = [f"Persona '{name}' deleted."]
    if result.sessions:
        parts.append(f"{result.sessions} chat(s) now use the default persona.")
    shared = sum(result.unscoped.values())
    if shared:
        parts.append(f"{shared} scoped item(s) are now shared by every persona.")
    return " ".join(parts)


@router.post("/personas/{persona_id}/delete")
async def delete_persona_form(
    persona_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    row = crud.get_persona(db, persona_id)
    if row is None:
        return _body_response(
            request, db, settings, edit=None, message=("error", "persona not found")
        )
    name = row.name
    submitted = await request.form()
    try:
        result = crud.delete_persona(
            db, persona_id, share_scoped=str(submitted.get("share_scoped") or "") == "1"
        )
    except crud.PersonaError as exc:
        return _body_response(
            request, db, settings, edit=persona_id, message=("error", exc.message)
        )
    logger.info("Persona %s deleted", persona_id)
    return _body_response(
        request, db, settings, edit=None, message=("success", _delete_message(name, result))
    )


@router.post("/personas/{persona_id}/scope")
async def scope_form(
    persona_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    submitted = await request.form()
    raw = str(submitted.get("item") or "")
    kind, _, item_id = raw.partition(":")
    if not item_id:
        kind = str(submitted.get("kind") or "")
        item_id = str(submitted.get("item_id") or "")
    remove = str(submitted.get("action") or "add") == "remove"
    try:
        crud.require_persona(db, persona_id)
        done = scoping.set_scope(
            db,
            kind.strip(),
            item_id,
            None if remove else persona_id,
            memory_store=_memory_store(settings) if kind.strip() == "memory" else None,
        )
    except crud.PersonaError as exc:
        db.rollback()
        return _body_response(
            request, db, settings, edit=persona_id, message=("error", exc.message)
        )
    label = scoping.KIND_LABELS.get(done["kind"], "Item")
    text = (
        f"{label} '{done['title']}' is shared by every persona again."
        if remove
        else f"{label} '{done['title']}' now applies only to this persona."
    )
    return _body_response(request, db, settings, edit=persona_id, message=("success", text))


# JSON API.


@router.get("/api/personas")
def list_personas_api(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Response:
    rows = crud.list_personas(db)
    default = next((r.id for r in rows if r.is_default), None)
    return _json({"personas": [crud.to_dict(r) for r in rows], "default_id": default})


@router.post("/api/personas")
async def create_persona_api(
    request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Response:
    try:
        body = await _read_json(request)
        make_default = body.pop("make_default", False) is True
        data = persona_model.PersonaIn.model_validate(body)
        row = crud.create_persona(db, data, make_default=make_default)
    except ValidationError as exc:
        db.rollback()
        return _problem("invalid persona", 400, persona_model.error_messages(exc))
    except crud.PersonaError as exc:
        db.rollback()
        return _problem(exc.message, exc.status, {exc.field: exc.message} if exc.field else None)
    return _json(persona_payload(db, row), 201)


@router.get("/api/personas/{persona_id}")
def get_persona_api(
    persona_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Response:
    row = crud.get_persona(db, persona_id)
    if row is None:
        return _problem("persona not found", 404)
    return _json(persona_payload(db, row))


@router.patch("/api/personas/{persona_id}")
async def update_persona_api(
    persona_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        body = await _read_json(request)
        data = persona_model.PersonaIn.model_validate(body)
        row = crud.update_persona(db, persona_id, data)
    except ValidationError as exc:
        db.rollback()
        return _problem("invalid persona", 400, persona_model.error_messages(exc))
    except crud.PersonaError as exc:
        db.rollback()
        return _problem(exc.message, exc.status, {exc.field: exc.message} if exc.field else None)
    return _json(persona_payload(db, row))


@router.delete("/api/personas/{persona_id}")
def delete_persona_api(
    persona_id: str,
    share_scoped: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Delete a persona. Refused (409) while knowledge is scoped to it, unless
    ``?share_scoped=true`` chooses to share that knowledge with every persona."""
    try:
        result = crud.delete_persona(db, persona_id, share_scoped=share_scoped)
    except crud.PersonaError as exc:
        return _problem(exc.message, exc.status)
    return _json({"deleted": persona_id, "sessions": result.sessions, "unscoped": result.unscoped})


@router.post("/api/personas/{persona_id}/default")
def make_default_api(
    persona_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Response:
    try:
        row = crud.set_default(db, persona_id)
    except crud.PersonaError as exc:
        return _problem(exc.message, exc.status)
    return _json(persona_payload(db, row))


@router.put("/api/personas/scope")
async def set_scope_api(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    try:
        body = await _read_json(request)
        kind = str(body.get("kind") or "")
        persona_id = body.get("persona_id")
        if persona_id is not None and not isinstance(persona_id, str):
            raise crud.PersonaError("persona_id must be a string or null", field="persona_id")
        done = scoping.set_scope(
            db,
            kind,
            str(body.get("item_id") or ""),
            persona_id or None,
            memory_store=_memory_store(settings) if kind == "memory" else None,
        )
    except crud.PersonaError as exc:
        db.rollback()
        return _problem(exc.message, exc.status, {exc.field: exc.message} if exc.field else None)
    return _json(done)


@router.put("/api/chat/sessions/{session_id}/persona")
async def set_session_persona_api(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        body = await _read_json(request)
        persona_id = body.get("persona_id")
        if persona_id is not None and not isinstance(persona_id, str):
            raise crud.PersonaError("persona_id must be a string or null", field="persona_id")
        session, persona = active.set_session_persona(db, user.id, session_id, persona_id)
    except crud.PersonaError as exc:
        db.rollback()
        return _problem(exc.message, exc.status)
    return _json(
        {
            "session_id": session.id,
            "persona_id": persona.id,
            "persona": {"id": persona.id, "name": persona.name},
        }
    )
