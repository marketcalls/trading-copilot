"""Settings UI: general preferences and the write-only OpenAlgo API key.

Routes:
    GET  /settings?tab=general|secrets   full page
    POST /settings/general               save preferences
    POST /settings/openalgo/key          store or replace the API key
    POST /settings/openalgo/key/delete   delete the API key

Every POST works as a plain form (redirect after success) and as an HTMX
request (returns the re-rendered panel plus an out-of-band flash).

The API key is write-only. It is read from the form, handed to
SecretsService.put and dropped; templates only ever get SecretInfo
(fingerprint and timestamps). Form fields are declared as plain strings with
defaults so FastAPI never answers with a 422 body, which would echo the
submitted value back to the client.

POST /settings/openalgo/test (the connection test) is served by
app/api/routes/connection.py; the panel here only renders its button.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_current_user, get_db, get_secrets_service, get_settings_service
from app.core.flash import flash
from app.core.markets import (
    BROKER_INTERVALS,
    DB_ONLY_INTERVALS,
    EXCHANGES,
    interval_display,
    normalise_tf_code,
)
from app.db.models import User
from app.db.repositories import timeframes as timeframes_repo
from app.services import timeframe_service
from app.services.secrets_service import MAX_SECRET_LENGTH, OPENALGO_API_KEY, SecretsService
from app.services.settings_service import ANSWER_STYLES, THEMES, Preferences, SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

TABS = ("general", "secrets")
ANSWER_STYLE_LABELS = {
    "structured_brief": "Structured brief",
    "concise": "Concise",
    "detailed": "Detailed",
}
THEME_LABELS = {"system": "Follow system", "light": "Light", "dark": "Dark"}
_STACK_SPLIT = re.compile(r"[\s,/]+")
# Pages carrying settings must not be kept by the browser or a proxy cache.
NO_STORE = {"Cache-Control": "no-store"}


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


# Preference form helpers.


def _stack_text(codes: list[str]) -> str:
    return ", ".join(interval_display(code) for code in codes)


# Codes a stack may use before discovery: every interval the history endpoint
# serves. Q and Y need OpenAlgo's local database, which no data request
# supports, so a stack holding them could never be loaded.
STACK_INTERVALS: tuple[str, ...] = tuple(c for c in BROKER_INTERVALS if c not in DB_ONLY_INTERVALS)


def _known_timeframe_codes(db: Session) -> set[str]:
    """Codes a stack may use: loadable broker intervals plus discovered or custom rows."""
    rows = {row.code for row in timeframes_repo.list_all(db)}
    return (set(STACK_INTERVALS) | rows) - DB_ONLY_INTERVALS


def _parse_stack(raw: str, known: set[str]) -> tuple[list[str], str | None]:
    """Split "M, W, D, 1H" into codes. Returns (codes, error message or None)."""
    codes: list[str] = []
    for token in _STACK_SPLIT.split(raw.strip()):
        if not token:
            continue
        code = normalise_tf_code(token)
        if code not in known:
            return [], f"Unknown timeframe: {token[:16]}."
        codes.append(code)
    if not codes:
        return [], "Enter at least one timeframe, for example M, W, D, 1H."
    return codes, None


def _validation_errors(exc: ValidationError) -> dict[str, str]:
    """Map pydantic errors to form field names, with readable messages."""
    errors: dict[str, str] = {}
    for err in exc.errors():
        loc = err.get("loc", ())
        key = str(loc[0]) if loc else "form"
        if key == "test_symbol":
            key = "test_exchange" if len(loc) > 1 and loc[1] == "exchange" else "test_symbol"
        message = str(err.get("msg", "Invalid value"))
        message = message.removeprefix("Value error, ")
        errors.setdefault(key, message[:1].upper() + message[1:])
    return errors


def _stack_warnings(db: Session, stack: list[str]) -> list[str]:
    """Stack entries the timeframes table does not offer (after discovery only)."""
    return [interval_display(code) for code in timeframe_service.missing_stack_codes(db, stack)]


def _prefs_form(prefs: Preferences) -> dict[str, str]:
    return {
        "openalgo_host": prefs.openalgo_host,
        "default_tf_stack": _stack_text(prefs.default_tf_stack),
        "answer_style": prefs.answer_style,
        "theme": prefs.theme,
        "test_symbol": prefs.test_symbol.symbol,
        "test_exchange": prefs.test_symbol.exchange,
    }


def _prefs_context(
    db: Session,
    prefs: Preferences,
    *,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "prefs": prefs,
        "form": form or _prefs_form(prefs),
        "prefs_errors": errors or {},
        "stack_warnings": _stack_warnings(db, prefs.default_tf_stack),
        "exchanges": EXCHANGES,
        "answer_styles": [(v, ANSWER_STYLE_LABELS.get(v, v)) for v in ANSWER_STYLES],
        "themes": [(v, THEME_LABELS.get(v, v)) for v in THEMES],
        "stack_examples": ", ".join(interval_display(code) for code in STACK_INTERVALS),
    }


def _openalgo_context(
    db: Session,
    prefs: Preferences,
    secrets: SecretsService,
    *,
    key_error: str | None = None,
) -> dict[str, Any]:
    return {
        "prefs": prefs,
        # Fingerprint and timestamps only. Never pass the key itself.
        "key_info": secrets.info(db, OPENALGO_API_KEY),
        "key_error": key_error,
        "check": prefs.last_connection_check,
    }


def _full_page(
    request: Request,
    db: Session,
    prefs_service: SettingsService,
    secrets: SecretsService,
    *,
    tab: str,
    prefs_context: dict[str, Any] | None = None,
    key_error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    prefs = prefs_service.get_all(db)
    context: dict[str, Any] = {"tab": tab, "tabs": TABS}
    context.update(prefs_context or _prefs_context(db, prefs))
    context.update(_openalgo_context(db, prefs, secrets, key_error=key_error))
    return render(
        request,
        "settings/index.html",
        context,
        status_code=status_code,
        headers=NO_STORE,
        active_nav="settings",
    )


def _partial(
    request: Request,
    name: str,
    context: dict[str, Any],
    *,
    message: str | None = None,
    level: str = "success",
    status_code: int = 200,
) -> HTMLResponse:
    """An HTMX panel response with an optional out-of-band flash message."""
    ctx = dict(context)
    ctx["oob_messages"] = [{"level": level, "message": message}] if message else []
    return render(request, name, ctx, status_code=status_code, headers=NO_STORE)


# Routes.


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    tab: str = "general",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> HTMLResponse:
    return _full_page(request, db, prefs_service, secrets, tab=tab if tab in TABS else TABS[0])


@router.post("/settings/general")
def save_general(
    request: Request,
    openalgo_host: str = Form(""),
    default_tf_stack: str = Form(""),
    answer_style: str = Form(""),
    theme: str = Form(""),
    test_symbol: str = Form(""),
    test_exchange: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> Response:
    form = {
        "openalgo_host": openalgo_host.strip(),
        "default_tf_stack": default_tf_stack.strip(),
        "answer_style": answer_style,
        "theme": theme,
        "test_symbol": test_symbol.strip(),
        "test_exchange": test_exchange,
    }
    current = prefs_service.get_all(db)
    errors: dict[str, str] = {}
    stack, stack_error = _parse_stack(form["default_tf_stack"], _known_timeframe_codes(db))
    if stack_error:
        errors["default_tf_stack"] = stack_error

    updated: Preferences | None = None
    if not errors:
        try:
            updated = prefs_service.update(
                db,
                {
                    "openalgo_host": form["openalgo_host"],
                    "default_tf_stack": stack,
                    "answer_style": form["answer_style"],
                    "theme": form["theme"],
                    "test_symbol": {
                        "symbol": form["test_symbol"],
                        "exchange": form["test_exchange"],
                    },
                },
            )
        except ValidationError as exc:
            db.rollback()
            errors = _validation_errors(exc)

    if updated is None:
        context = _prefs_context(db, current, form=form, errors=errors)
        if _is_htmx(request):
            return _partial(
                request,
                "settings/_prefs.html",
                context,
                message="Not saved. Fix the highlighted fields.",
                level="error",
                status_code=400,
            )
        return _full_page(
            request,
            db,
            prefs_service,
            secrets,
            tab="general",
            prefs_context=context,
            status_code=400,
        )

    logger.info("Preferences updated")
    message, level = "Settings saved.", "success"
    if updated.openalgo_host != current.openalgo_host and secrets.delete(db, OPENALGO_API_KEY):
        # The stored key was entered for the old host. Never send it to a new
        # one: whoever changes the host must also know the key.
        logger.info("OpenAlgo host changed; the stored API key was deleted")
        message, level = (
            "Settings saved. The OpenAlgo host changed, so the stored API key was deleted. "
            "Enter the key again under Secrets.",
            "warning",
        )
    if _is_htmx(request) and updated.theme == current.theme:
        return _partial(
            request,
            "settings/_prefs.html",
            _prefs_context(db, updated),
            message=message,
            level=level,
        )
    flash(request.session, message, level)  # type: ignore[arg-type]
    if _is_htmx(request):
        # The theme lives on <html>; a full reload is the simplest way to apply it.
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return RedirectResponse("/settings?tab=general", status_code=303)


@router.post("/settings/openalgo/key")
def save_api_key(
    request: Request,
    api_key: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> Response:
    value = api_key.strip()
    # The value is never included in a message, a log line or a response.
    error: str | None = None
    if not value:
        error = "Enter the API key from your OpenAlgo dashboard."
    elif len(value) > MAX_SECRET_LENGTH:
        error = "That value is too long to be an API key."
    elif any(ch.isspace() or not ch.isprintable() for ch in value):
        error = "The API key must not contain spaces or control characters."

    if error is None:
        try:
            # Bound to the current host: the key never opens for another one.
            secrets.put(db, OPENALGO_API_KEY, value, context=prefs_service.openalgo_host(db))
        except ValueError:
            db.rollback()
            error = "The API key could not be stored. Check the value and try again."

    if error is not None:
        if _is_htmx(request):
            prefs = prefs_service.get_all(db)
            return _partial(
                request,
                "settings/_openalgo.html",
                _openalgo_context(db, prefs, secrets, key_error=error),
                message="API key not saved.",
                level="error",
                status_code=400,
            )
        return _full_page(
            request, db, prefs_service, secrets, tab="secrets", key_error=error, status_code=400
        )

    message = "OpenAlgo API key saved. Use Test connection to check it."
    if _is_htmx(request):
        prefs = prefs_service.get_all(db)
        return _partial(
            request,
            "settings/_openalgo.html",
            _openalgo_context(db, prefs, secrets),
            message=message,
        )
    flash(request.session, message, "success")
    return RedirectResponse("/settings?tab=secrets", status_code=303)


@router.post("/settings/openalgo/key/delete")
def delete_api_key(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> Response:
    deleted = secrets.delete(db, OPENALGO_API_KEY)
    message, level = (
        ("OpenAlgo API key deleted.", "success") if deleted else ("No API key was stored.", "info")
    )
    if _is_htmx(request):
        prefs = prefs_service.get_all(db)
        return _partial(
            request,
            "settings/_openalgo.html",
            _openalgo_context(db, prefs, secrets),
            message=message,
            level=level,
        )
    flash(request.session, message, level)  # type: ignore[arg-type]
    return RedirectResponse("/settings?tab=secrets", status_code=303)
