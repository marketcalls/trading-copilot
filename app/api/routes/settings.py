"""Settings UI: general preferences and the write-only OpenAlgo API key.

Routes:
    GET  /settings?tab=general|secrets   full page
    POST /settings/general               save preferences
    POST /settings/chart                 save chart review tolerances and demo parameters
    POST /settings/chart/reset           chart review tolerances and demo parameters to defaults
    POST /settings/analysis, /settings/agents, /settings/replay and
         /settings/{key}/reset           the panels of the Analysis and Agents tabs
                                         (settings_analysis.py, settings_limits.py)
    POST /settings/uploads, /settings/lessons   image upload limits and lesson capture
                                         (app/api/routes/settings_limits.py)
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
from app.api.routes.settings_panels import field_bounds
from app.core.flash import flash
from app.core.markets import (
    BROKER_INTERVALS,
    DB_ONLY_INTERVALS,
    EXCHANGES,
    interval_display,
    normalise_tf_code,
)
from app.db.models import User
from app.db.repositories import settings as settings_repo
from app.db.repositories import timeframes as timeframes_repo
from app.services import timeframe_service
from app.services.chart import chart_settings
from app.services.secrets_service import MAX_SECRET_LENGTH, OPENALGO_API_KEY, SecretsService
from app.services.settings_service import ANSWER_STYLES, THEMES, Preferences, SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

TABS = ("general", "analysis", "agents", "secrets", "models")
ANSWER_STYLE_LABELS = {
    "structured_brief": "Structured brief",
    "concise": "Concise",
    "detailed": "Detailed",
}
THEME_LABELS = {"system": "Follow system", "light": "Light", "dark": "Dark"}
_STACK_SPLIT = re.compile(r"[\s,/]+")
# Pages carrying settings must not be kept by the browser or a proxy cache.
NO_STORE = {"Cache-Control": "no-store"}
# Chart review settings shown on the General tab: (section, field, label, help).
# Ranges and defaults live on the pydantic models in chart_settings.
CHART_FIELDS: tuple[tuple[str, str, str, str], ...] = (
    ("tolerances", "price_tolerance_pct", "Price tolerance (% of price)",
     "How far a proposed level, line or swing may sit outside its bar's range."),
    ("tolerances", "price_tolerance_ticks", "Price tolerance (ticks)",
     "Minimum tolerance in ticks; the larger of the two applies."),
    ("tolerances", "zone_tolerance_pct", "Zone tolerance (% of price)",
     "For zone edges, checked against every bar the zone covers."),
    ("tolerances", "text_tolerance_pct", "Text note tolerance (% of price)",
     "Notes sit above or below bars, so they get more room."),
    ("tolerances", "default_tick_size", "Default tick size",
     "Used when OpenAlgo has no tick size for the instrument."),
    ("tolerances", "max_anchor_span_bars", "Widest drawing (bars)",
     "Anchors further apart than this are refused."),
    ("tolerances", "max_fetch_windows", "Bar windows per proposal call",
     "Limits how much history one proposal call may load."),
    ("demo", "lookback_bars", "Demo lookback (bars)",
     "Bars the Demo proposals look at, never more than the chart's default window."),
    ("demo", "pivot_left", "Demo pivot bars (left)",
     "Bars before a pivot that must be lower or higher."),
    ("demo", "pivot_right", "Demo pivot bars (right)", "Bars after a pivot that confirm it."),
    ("demo", "balance_min_bars", "Demo balance range, minimum bars",
     "Bars a Demo balance range must span."),
    ("demo", "balance_max_range_pct", "Demo balance range, largest height (%)",
     "Taller ranges are not proposed."),
    ("demo", "max_swing_markers", "Demo swing markers", "Swing markers one Demo run proposes."),
    ("tolerances", "hint_count", "Valid bar times listed on a rejection",
     "Nearest valid bar times a refused anchor lists."),
    ("tolerances", "diff_atr_period", "ATR period of edit distances",
     "Edit distances in lessons and metrics are measured in this ATR."),
    ("tolerances", "symbol_ttl_hours", "Instrument data refresh (hours)",
     "Tick size and lot size are fetched again after this."),
)  # fmt: skip
CHART_MODELS: dict[str, type[Any]] = {
    "tolerances": chart_settings.ChartTolerances,
    "demo": chart_settings.DemoSettings,
}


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


def _chart_context(
    db: Session,
    *,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    saved = {
        "tolerances": chart_settings.load_tolerances(db).model_dump(),
        "demo": chart_settings.load_demo(db).model_dump(),
    }
    current = {name: str(saved[section][name]) for section, name, _l, _h in CHART_FIELDS}
    defaults = {section: model().model_dump() for section, model in CHART_MODELS.items()}
    return {
        "chart_fields": [(name, label, hint) for _s, name, label, hint in CHART_FIELDS],
        "chart_meta": {
            name: {
                "bounds": field_bounds(CHART_MODELS[section], name),
                "default": str(defaults[section][name]),
            }
            for section, name, _l, _h in CHART_FIELDS
        },
        "chart_form": form or current,
        "chart_errors": errors or {},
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
    chart_context: dict[str, Any] | None = None,
    key_error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    prefs = prefs_service.get_all(db)
    context: dict[str, Any] = {"tab": tab, "tabs": TABS}
    context.update(prefs_context or _prefs_context(db, prefs))
    context.update(chart_context or _chart_context(db))
    from app.api.routes.settings_limits import panels_context  # avoids an import cycle

    context.update(panels_context(db))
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


@router.post("/settings/chart")
async def save_chart(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> Response:
    """Save the chart review tolerances and demo parameters (both validated first)."""
    submitted = await request.form()
    current = _chart_context(db)["chart_form"]
    # A field the form did not post keeps its saved value (an older page).
    form = {
        name: str(submitted.get(name) or "").strip()[:32] if name in submitted else current[name]
        for _s, name, _l, _h in CHART_FIELDS
    }
    changes: dict[str, dict[str, str]] = {"tolerances": {}, "demo": {}}
    for section, name, _label, _hint in CHART_FIELDS:
        changes[section][name] = form[name]
    errors: dict[str, str] = {}
    models = {
        "tolerances": (chart_settings.ChartTolerances, chart_settings.load_tolerances),
        "demo": (chart_settings.DemoSettings, chart_settings.load_demo),
    }
    validated: dict[str, Any] = {}
    for section, (model, load) in models.items():
        try:
            validated[section] = model.model_validate({**load(db).model_dump(), **changes[section]})
        except ValidationError as exc:
            errors.update(_validation_errors(exc))
    if errors:
        context = _chart_context(db, form=form, errors=errors)
        if _is_htmx(request):
            return _partial(
                request,
                "settings/_chart.html",
                context,
                message="Chart settings not saved. Fix the highlighted fields.",
                level="error",
                status_code=400,
            )
        return _full_page(
            request,
            db,
            prefs_service,
            secrets,
            tab="general",
            chart_context=context,
            status_code=400,
        )
    chart_settings.save_tolerances(db, validated["tolerances"].model_dump())
    chart_settings.save_demo(db, validated["demo"].model_dump())
    logger.info("Chart review settings updated")
    if _is_htmx(request):
        return _partial(
            request, "settings/_chart.html", _chart_context(db), message="Chart settings saved."
        )
    flash(request.session, "Chart settings saved.", "success")
    return RedirectResponse("/settings?tab=general", status_code=303)


@router.post("/settings/chart/reset")
def reset_chart(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> Response:
    """Forget the saved chart tolerances and demo parameters (the defaults apply)."""
    settings_repo.delete_value(db, chart_settings.TOLERANCES_KEY)
    settings_repo.delete_value(db, chart_settings.DEMO_KEY)
    db.commit()
    logger.info("Chart review settings reset to the defaults")
    message = "Chart settings reset to the defaults."
    if _is_htmx(request):
        return _partial(request, "settings/_chart.html", _chart_context(db), message=message)
    flash(request.session, message, "success")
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
