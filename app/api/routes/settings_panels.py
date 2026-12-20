"""The settings panel framework: a pydantic model rendered as a form.

A :class:`Panel` names its fields, the tab of /settings it sits on, and how
it is loaded, saved and reset; settings/_limits.html renders any panel.
Every field shows the current value, its allowed range (read from the
pydantic model, so the ceilings in the service modules are the only source)
and its default. :func:`save_panel` validates a POST as a whole: on an error
nothing is saved and the HTMX response re-renders the panel with the
messages; a plain form post flashes them and redirects back.
:func:`reset_panel` forgets the saved row, so the defaults apply.

Used by app/api/routes/settings_limits.py and settings_analysis.py.
"""

from __future__ import annotations

import logging
import types
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from fastapi import Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.core.flash import flash
from app.db.repositories import settings as settings_repo
from app.templating import render

logger = logging.getLogger(__name__)

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_FIELD_CHARS: Final = 32
TabName = Literal["general", "analysis", "agents"]
TAB_CONTEXT_KEYS: Final[dict[str, str]] = {
    "general": "limit_panels",
    "analysis": "analysis_panels",
    "agents": "agents_panels",
}


class FieldParseError(ValueError):
    """A field's text could not be turned into a value (the message is user-facing)."""


@dataclass(frozen=True, slots=True)
class Codec:
    """Text form of a non-scalar field (a list) and back. ``parse`` raises FieldParseError."""

    to_text: Callable[[Any], str]
    parse: Callable[[str], Any]
    max_chars: int = 400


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
    reset: Callable[[Session], Any]
    tab: TabName = "general"
    # (heading, field names); empty means one section without a heading.
    sections: tuple[tuple[str, tuple[str, ...]], ...] = ()
    codecs: Mapping[str, Codec] = field(default_factory=dict)


def reset_key(key: str) -> Callable[[Session], None]:
    """A reset that deletes the ``app_settings`` row ``key`` (defaults apply again)."""

    def reset(db: Session) -> None:
        settings_repo.delete_value(db, key)
        db.commit()

    return reset


# Field introspection.


def _annotation(model: type[BaseModel], name: str) -> Any:
    return model.model_fields[name].annotation


def is_bool(model: type[BaseModel], name: str) -> bool:
    return _annotation(model, name) is bool


def choices(model: type[BaseModel], name: str) -> tuple[str, ...]:
    """The allowed values of a Literal field, or () for any other type."""
    annotation = _annotation(model, name)
    if typing.get_origin(annotation) is Literal:
        return tuple(str(v) for v in typing.get_args(annotation))
    return ()


def _optional(annotation: Any) -> bool:
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        return type(None) in typing.get_args(annotation)
    return False


def field_bounds(model: type[BaseModel], name: str) -> str:
    """The allowed range of a numeric field, as text ("at least 1, at most 50")."""
    low: Any = None
    high: Any = None
    for item in model.model_fields[name].metadata:
        if getattr(item, "ge", None) is not None:
            low = item.ge
        if getattr(item, "gt", None) is not None:
            low = f"more than {item.gt:g}"
        if getattr(item, "le", None) is not None:
            high = item.le
    parts = []
    if low is not None:
        parts.append(low if isinstance(low, str) else f"at least {low:,}")
    if high is not None:
        parts.append(f"at most {high:,}")
    return ", ".join(parts)


def _default_text(panel: Panel, name: str) -> str:
    default = panel.model().model_dump()[name]
    if name in panel.codecs:
        return panel.codecs[name].to_text(default) or "(empty)"
    if isinstance(default, bool):
        return "on" if default else "off"
    return str(default)


def panel_context(
    db: Session,
    panel: Panel,
    *,
    form: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """What settings/_limits.html renders for one panel."""
    saved = panel.load(db).model_dump()
    by_name: dict[str, dict[str, Any]] = {}
    for name, label, hint in panel.fields:
        boolean = is_bool(panel.model, name)
        options = choices(panel.model, name)
        codec = panel.codecs.get(name)
        if form is not None and name in form:
            value = form[name]
        elif codec is not None:
            value = codec.to_text(saved[name])
        else:
            value = saved[name]
        kind = "bool" if boolean else "choice" if options else "text" if codec else "number"
        by_name[name] = {
            "name": name,
            "label": label,
            "hint": hint,
            "kind": kind,
            "bool": boolean,
            "options": options,
            "value": value if boolean else str(value),
            "bounds": field_bounds(panel.model, name) if kind == "number" else "",
            "default": _default_text(panel, name),
            "max_chars": codec.max_chars if codec else MAX_FIELD_CHARS,
            "error": (errors or {}).get(name),
        }
    layout = panel.sections or (("", tuple(name for name, _l, _h in panel.fields)),)
    sections = [
        {"title": title, "fields": [by_name[n] for n in names if n in by_name]}
        for title, names in layout
    ]
    return {
        "key": panel.key,
        "title": panel.title,
        "intro": panel.intro,
        "action": panel.action,
        "reset_action": f"/settings/{panel.key}/reset",
        "fields": [by_name[name] for name, _l, _h in panel.fields],
        "sections": sections,
        "form_error": (errors or {}).get("form"),
    }


def group_by_tab(db: Session, panels: typing.Iterable[Panel]) -> dict[str, Any]:
    """Rendered panels for the full settings page, grouped by tab.

    ``limit_panels`` (the General tab) keeps its name for settings/index.html.
    """
    out: dict[str, Any] = {name: [] for name in TAB_CONTEXT_KEYS.values()}
    for panel in panels:
        out[TAB_CONTEXT_KEYS[panel.tab]].append(panel_context(db, panel))
    return out


def validation_errors(exc: ValidationError) -> dict[str, str]:
    found: dict[str, str] = {}
    for err in exc.errors(include_url=False, include_input=False):
        loc = err.get("loc", ())
        key = str(loc[0]) if loc else "form"
        message = str(err.get("msg", "Invalid value")).removeprefix("Value error, ")
        found.setdefault(key, message[:1].upper() + message[1:])
    return found


def _render_panel(
    request: Request,
    panel_ctx: dict[str, Any],
    *,
    message: str,
    level: str,
    status_code: int = 200,
) -> Response:
    context = {"panel": panel_ctx, "oob_messages": [{"level": level, "message": message}]}
    return render(
        request, "settings/_limits.html", context, status_code=status_code, headers=NO_STORE
    )


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


async def save_panel(request: Request, db: Session, panel: Panel) -> Response:
    """Validate a posted panel as a whole and store it, or re-render it with the errors."""
    submitted = await request.form()
    form: dict[str, Any] = {}
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name, _label, _hint in panel.fields:
        codec = panel.codecs.get(name)
        if is_bool(panel.model, name):
            # An unchecked box is not posted at all.
            changes[name] = submitted.get(name) in ("1", "on", "true")
            form[name] = changes[name]
            continue
        limit = codec.max_chars if codec else MAX_FIELD_CHARS
        text = str(submitted.get(name) or "").strip()[:limit]
        form[name] = text
        if codec is None:
            changes[name] = text
            continue
        try:
            changes[name] = codec.parse(text)
        except FieldParseError as exc:
            errors[name] = str(exc)
    if not errors:
        try:
            panel.save(db, changes)
        except ValidationError as exc:
            db.rollback()
            errors = validation_errors(exc)
        except ValueError as exc:
            db.rollback()
            errors = {"form": str(exc)[:200]}
    if errors:
        logger.info("Settings %s not saved: %d invalid field(s)", panel.key, len(errors))
        if _is_htmx(request):
            return _render_panel(
                request,
                panel_context(db, panel, form=form, errors=errors),
                message=f"{panel.title} not saved. Fix the highlighted fields.",
                level="error",
                status_code=400,
            )
        summary = "; ".join(f"{k}: {v}" for k, v in errors.items())
        flash(request.session, f"{panel.title} not saved: {summary}", "error")
        return RedirectResponse(f"/settings?tab={panel.tab}", status_code=303)
    logger.info("Settings %s updated", panel.key)
    if _is_htmx(request):
        return _render_panel(
            request, panel_context(db, panel), message=f"{panel.title} saved.", level="success"
        )
    flash(request.session, f"{panel.title} saved.", "success")
    return RedirectResponse(f"/settings?tab={panel.tab}", status_code=303)


def reset_panel(request: Request, db: Session, panel: Panel) -> Response:
    """Forget the saved values of a panel; the defaults apply from the next use."""
    panel.reset(db)
    logger.info("Settings %s reset to the defaults", panel.key)
    message = f"{panel.title} reset to the defaults."
    if _is_htmx(request):
        return _render_panel(request, panel_context(db, panel), message=message, level="success")
    flash(request.session, message, "success")
    return RedirectResponse(f"/settings?tab={panel.tab}", status_code=303)
