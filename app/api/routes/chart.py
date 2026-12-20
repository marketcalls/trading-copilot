"""Chart API: chart state, annotations (agent drawings) and pinned indicators.

The /workspace page itself is served by app/api/routes/workspace.py.

JSON API (every route needs a login; unsafe methods need the X-CSRF-Token
header like the rest of the app; answers never contain secrets):

- GET  /api/chart/state?symbol&exchange: the normalized state the agent reads.
- PUT  /api/chart/state {symbol, exchange, timeframe?, layout?, visible_range?, version}.
- GET  /api/chart/semantics: semantic catalogue, palette and saved tolerances.
- GET  /api/chart/annotations?symbol&exchange&timeframe&include_rejected&theme:
  annotations with their openalgo-charts drawing (``native``) and label
  companions (``companions``).
- POST /api/chart/annotations/propose, /demo, /clear-agent.
- POST /api/chart/annotations/{id}/accept | reject | edit | restore,
  DELETE /api/chart/annotations/{id}?version=, GET .../{id}, .../{id}/events.
- GET  /api/chart/annotations/panel: the review list as an HTMX partial.
- GET/POST /api/chart/indicators, DELETE /api/chart/indicators/{id},
  GET /api/chart/indicators/{id}/series?timeframe&from&to&bars.

- GET/PUT /api/chart/settings: the saved geometry tolerances and demo
  parameters (validated; the PUT needs the CSRF header like every write).

Accept, reject, demo and clear-agent also take HTMX form posts from the
panel; those answer with the re-rendered panel and an
``HX-Trigger: copilot:chart-reload`` header so the charts reload. The
panel itself listens for ``copilot:annotations-changed`` (changes made on
the chart), not for the event its own answers raise, so a message or error
in the answer is not replaced by a second, self-triggered refresh.

Every route that returns an annotation with its drawings takes an optional
``theme`` (light or dark; default: the saved theme preference), 409 bodies
included, so a re-render never falls back to the other palette.

A version conflict is a 409 whose body carries the current record
(``annotation`` or ``state``) so the client can re-render at once.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, get_settings_service
from app.api.routes.bars import parse_bound
from app.api.routes.indicators import get_indicator_service
from app.db.models import User
from app.services.chart import (
    chart_indicator_service,
    chart_settings,
    chart_state_service,
    semantics,
)
from app.services.chart.adapter import reject_viewport_keys
from app.services.chart.annotation_service import AnnotationService, with_native
from app.services.chart.common import series_identity, timeframe_code
from app.services.chart.errors import (
    ChartError,
    ChartValidationError,
    ConflictError,
    PayloadTooLargeError,
)
from app.services.chart.symbols import SymbolService
from app.services.indicator_params import IndicatorError
from app.services.indicator_service import IndicatorService
from app.services.ohlcv_service import BarsRequestError
from app.services.settings_service import SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
# Raised by the panel's own answers; only the charts listen for it.
CHART_RELOAD_EVENT: Final = "copilot:chart-reload"
MAX_BODY_BYTES: Final = 512 * 1024
# Indicator errors by type; anything else (no bars from OpenAlgo) is a 502.
_INDICATOR_STATUS: Final[dict[str, int]] = {
    "unknown_indicator": 404,
    "invalid_params": 400,
    "invalid_request": 400,
    "indicator_unavailable": 409,
    "compute_error": 422,
}


# Dependencies.


def _clock(request: Request) -> Callable[[], datetime]:
    clock = getattr(request.app.state, "copilot_clock", None)
    return clock or (lambda: datetime.now(UTC))


def get_annotation_service(
    request: Request, indicators: IndicatorService = Depends(get_indicator_service)
) -> AnnotationService:
    # Built per request from app-scoped collaborators; it holds no state.
    clock = _clock(request)
    settings = getattr(request.app.state, "settings", None)
    return AnnotationService(
        request.app.state.ohlcv_service,
        symbols=SymbolService(getattr(request.app.state, "gateway", None), clock=clock),
        indicators=indicators,
        clock=clock,
        history_floor=getattr(settings, "history_floor", None),
    )


# Helpers.


def _error(exc: ChartError, *, theme: str = "light") -> JSONResponse:
    body: dict[str, Any] = {"detail": exc.message, "error_type": exc.error_type}
    if exc.hints:
        body["hints"] = exc.hints
    if isinstance(exc, ConflictError) and exc.current is not None:
        current = exc.current
        if "tool" in current:
            body["annotation"] = with_native(current, theme=theme, show_rejected=True)
        else:
            body["state"] = current
    return JSONResponse(body, status_code=exc.status_code, headers=NO_STORE)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _check_declared_length(request: Request) -> None:
    """Refuse a body whose Content-Length is over the limit before reading any of it."""
    declared = request.headers.get("content-length")
    if declared is None:
        return
    try:
        length = int(declared)
    except ValueError:
        raise ChartValidationError("invalid Content-Length") from None
    if length > MAX_BODY_BYTES:
        raise PayloadTooLargeError(f"request body is larger than {MAX_BODY_BYTES} bytes")


async def _read_limited(request: Request) -> bytes:
    """The raw body, read chunk by chunk and abandoned once it passes the limit.

    ``request.body()`` would buffer all of it first; the CSRF middleware
    only caps buffering for form posts, so a JSON body with a valid token
    would otherwise reach memory whole, whatever its size (chunked bodies
    carry no Content-Length to check up front).
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise PayloadTooLargeError(f"request body is larger than {MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _body(request: Request) -> dict[str, Any]:
    """The request body as a dict: JSON, or form fields from an HTMX post."""
    _check_declared_length(request)
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
        form = await request.form()
        return {k: v for k, v in form.items() if isinstance(v, str) and k != "csrf_token"}
    raw = await _read_limited(request)
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ChartValidationError("body must be JSON") from exc
    if not isinstance(body, dict):
        raise ChartValidationError("body must be a JSON object")
    return body


def _form_int(value: Any, what: str) -> Any:
    """Form fields arrive as text; JSON numbers pass through unchanged."""
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            raise ChartValidationError(f"{what} must be a whole number") from None
    return value


def _theme(request: Request, db: Session, settings: SettingsService, value: str | None) -> str:
    return semantics.theme_or_default(value, settings.theme(db))


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _panel(
    request: Request,
    db: Session,
    user: User,
    service: AnnotationService,
    symbol: Any,
    exchange: Any,
    timeframe: Any,
    *,
    include_rejected: bool = False,
    error: str | None = None,
    message: str | None = None,
    changed: dict[str, Any] | None = None,
) -> HTMLResponse:
    """The review panel partial; ``changed`` adds the HX-Trigger for the charts.

    The trigger is ``copilot:chart-reload``, which the panel does not listen
    for: the panel already is the fresh copy, and a self-triggered refresh
    would wipe the message or error this answer carries.
    """
    sym, ex = series_identity(symbol, exchange)
    tf = timeframe_code(timeframe) if timeframe not in (None, "") else None
    items = service.list_annotations(db, user.id, sym, ex, tf, include_rejected=include_rejected)
    headers = dict(NO_STORE)
    if changed is not None:
        headers["HX-Trigger"] = json.dumps({CHART_RELOAD_EVENT: changed})
    return render(
        request,
        "partials/_annotation_panel.html",
        {
            "symbol": sym,
            "exchange": ex,
            "timeframe": tf or "",
            "annotations": items,
            "include_rejected": include_rejected,
            "error": error,
            "message": message,
        },
        headers=headers,
    )


# Chart state.


@router.get("/api/chart/state")
def get_chart_state(
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        state = service.get_chart_state(
            db, user.id, symbol, exchange, topdown_stack=settings_service.default_tf_stack(db)
        )
    except ChartError as exc:
        return _error(exc)
    return _json(state)


@router.put("/api/chart/state")
async def put_chart_state(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        body = await _body(request)
        fields: dict[str, Any] = {
            "version": body.get("version"),
            "timeframe": body.get("timeframe"),
            "layout": body.get("layout"),
        }
        if "visible_range" in body:
            fields["visible_range"] = body["visible_range"]
        state = chart_state_service.save_state(
            db, user.id, body.get("symbol"), body.get("exchange"), **fields
        )
    except ChartError as exc:
        return _error(exc)
    return _json(state)


@router.get("/api/chart/semantics")
def get_semantics(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return _json(
        {
            **semantics.catalogue(),
            "tolerances": chart_settings.load_tolerances(db).model_dump(),
            "demo": chart_settings.load_demo(db).model_dump(),
        }
    )


def _chart_settings(db: Session) -> dict[str, Any]:
    return {
        "tolerances": chart_settings.load_tolerances(db).model_dump(),
        "demo": chart_settings.load_demo(db).model_dump(),
    }


@router.get("/api/chart/settings")
def get_chart_settings(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return _json(_chart_settings(db))


@router.put("/api/chart/settings")
async def put_chart_settings(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Change saved tolerances and demo parameters: ``{tolerances?: {}, demo?: {}}``.

    Only the fields given change; every value is validated (ranges in
    chart_settings) and nothing is stored when any of them is invalid.
    """
    try:
        body = await _body(request)
        unknown = set(body) - {"tolerances", "demo"}
        if unknown:
            raise ChartValidationError(f"unknown section(s): {', '.join(sorted(unknown))}")
        sections = {
            "tolerances": (chart_settings.ChartTolerances, chart_settings.load_tolerances),
            "demo": (chart_settings.DemoSettings, chart_settings.load_demo),
        }
        validated: dict[str, Any] = {}
        for key, (model, load) in sections.items():
            changes = body.get(key)
            if changes is None:
                continue
            if not isinstance(changes, dict):
                raise ChartValidationError(f"{key} must be an object")
            unknown_fields = set(changes) - set(model.model_fields)
            if unknown_fields:
                raise ChartValidationError(
                    f"unknown {key} field(s): {', '.join(sorted(unknown_fields))}"
                )
            try:
                validated[key] = model.model_validate({**load(db).model_dump(), **changes})
            except ValueError as exc:
                raise ChartValidationError(f"invalid {key}: {exc}") from exc
        # Both sections are validated before either is written.
        if "tolerances" in validated:
            chart_settings.save_tolerances(db, validated["tolerances"].model_dump())
        if "demo" in validated:
            chart_settings.save_demo(db, validated["demo"].model_dump())
    except ChartError as exc:
        return _error(exc)
    return _json(_chart_settings(db))


# Annotations.


@router.get("/api/chart/annotations")
def list_annotations(
    request: Request,
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    timeframe: str | None = Query(None, max_length=16),
    include_rejected: str | None = Query("0", max_length=5),
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    show_rejected = _flag(include_rejected)
    chart_theme = _theme(request, db, settings_service, theme)
    try:
        items = service.list_annotations(
            db, user.id, symbol, exchange, timeframe, include_rejected=show_rejected
        )
    except ChartError as exc:
        return _error(exc)
    return _json(
        {
            "theme": chart_theme,
            "annotations": [
                with_native(item, theme=chart_theme, show_rejected=show_rejected) for item in items
            ],
        }
    )


@router.post("/api/chart/annotations/propose")
async def propose(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        body = await _body(request)
        result = await service.propose(
            db,
            user.id,
            body.get("symbol"),
            body.get("exchange"),
            body.get("timeframe"),
            body.get("annotations"),
            source=body.get("source"),
        )
    except ChartError as exc:
        return _error(exc)
    return _json(result, status_code=201 if result["created"] else 200)


@router.post("/api/chart/annotations/demo")
async def demo_proposals(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    body: dict[str, Any] = {}
    try:
        body = await _body(request)
        params = body.get("params")
        if params is not None and not isinstance(params, dict):
            raise ChartValidationError("params must be an object")
        result = await service.demo_proposals(
            db, user.id, body.get("symbol"), body.get("exchange"), body.get("timeframe"), params
        )
    except ChartError as exc:
        if _is_htmx(request) and body:
            return _panel_or_error(request, db, user, service, body, exc)
        return _error(exc)
    if _is_htmx(request):
        message = f"{len(result['created'])} demo proposals created"
        if result["rejected"]:
            message += f", {len(result['rejected'])} rejected by validation"
        return _panel(
            request,
            db,
            user,
            service,
            body.get("symbol"),
            body.get("exchange"),
            body.get("timeframe"),
            message=message + ".",
            changed={"action": "demo", "created": [a["id"] for a in result["created"]]},
        )
    return _json(result, status_code=201 if result["created"] else 200)


@router.post("/api/chart/annotations/clear-agent")
async def clear_agent(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    body: dict[str, Any] = {}
    try:
        body = await _body(request)
        cleared = service.clear_agent(
            db, user.id, body.get("symbol"), body.get("exchange"), body.get("timeframe")
        )
    except ChartError as exc:
        if _is_htmx(request) and body:
            return _panel_or_error(request, db, user, service, body, exc)
        return _error(exc)
    if _is_htmx(request):
        return _panel(
            request,
            db,
            user,
            service,
            body.get("symbol"),
            body.get("exchange"),
            body.get("panel_timeframe", body.get("timeframe")),
            message=f"{len(cleared)} agent proposals cleared.",
            changed={"action": "clear-agent", "cleared": cleared},
        )
    return _json({"cleared": cleared})


@router.get("/api/chart/annotations/panel", response_class=HTMLResponse)
def annotation_panel(
    request: Request,
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    timeframe: str | None = Query(None, max_length=16),
    include_rejected: str | None = Query("0", max_length=5),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        return _panel(
            request,
            db,
            user,
            service,
            symbol,
            exchange,
            timeframe,
            include_rejected=_flag(include_rejected),
        )
    except ChartError as exc:
        return _error(exc)


def _panel_or_error(
    request: Request,
    db: Session,
    user: User,
    service: AnnotationService,
    body: dict[str, Any],
    exc: ChartError,
) -> Response:
    """An HTMX action failed: show the message in the re-rendered panel."""
    try:
        return _panel(
            request,
            db,
            user,
            service,
            body.get("symbol"),
            body.get("exchange"),
            body.get("panel_timeframe", body.get("timeframe")),
            include_rejected=_flag(body.get("include_rejected")),
            error=exc.message,
            changed={"action": "error"},
        )
    except ChartError:
        return _error(exc)


@router.get("/api/chart/annotations/{annotation_id}")
def get_annotation(
    request: Request,
    annotation_id: str,
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        item = service.get(db, user.id, annotation_id)
    except ChartError as exc:
        return _error(exc)
    chart_theme = _theme(request, db, settings_service, theme)
    return _json(with_native(item, theme=chart_theme, show_rejected=True))


@router.get("/api/chart/annotations/{annotation_id}/events")
def annotation_events(
    annotation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        return _json({"events": service.events(db, user.id, annotation_id)})
    except ChartError as exc:
        return _error(exc)


async def _review(
    request: Request,
    db: Session,
    user: User,
    service: AnnotationService,
    annotation_id: str,
    action: str,
    theme: str = "light",
) -> Response:
    """Accept, reject or restore; JSON for fetch, the panel for HTMX."""
    body: dict[str, Any] = {}
    try:
        body = await _body(request)
        version = _form_int(body.get("version"), "version")
        if action == "accept":
            item = service.accept(db, user.id, annotation_id, version)
        elif action == "reject":
            item = service.reject(db, user.id, annotation_id, version, body.get("reason") or None)
        else:
            item = service.restore(db, user.id, annotation_id, version)
    except ChartError as exc:
        if _is_htmx(request):
            current = service_get_safe(service, db, user, annotation_id)
            if current is not None:
                fallback = {"symbol": current["symbol"], "exchange": current["exchange"], **body}
                return _panel_or_error(request, db, user, service, fallback, exc)
        return _error(exc, theme=theme)
    if _is_htmx(request):
        return _panel(
            request,
            db,
            user,
            service,
            item["symbol"],
            item["exchange"],
            body.get("panel_timeframe") or None,
            include_rejected=_flag(body.get("include_rejected")),
            changed={"action": action, "id": item["id"], "status": item["status"]},
        )
    return _json(with_native(item, theme=theme, show_rejected=True))


def service_get_safe(
    service: AnnotationService, db: Session, user: User, annotation_id: str
) -> dict[str, Any] | None:
    try:
        return service.get(db, user.id, annotation_id)
    except ChartError:
        return None


@router.post("/api/chart/annotations/{annotation_id}/accept")
async def accept(
    request: Request,
    annotation_id: str,
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    chart_theme = _theme(request, db, settings_service, theme)
    return await _review(request, db, user, service, annotation_id, "accept", chart_theme)


@router.post("/api/chart/annotations/{annotation_id}/reject")
async def reject(
    request: Request,
    annotation_id: str,
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    chart_theme = _theme(request, db, settings_service, theme)
    return await _review(request, db, user, service, annotation_id, "reject", chart_theme)


@router.post("/api/chart/annotations/{annotation_id}/restore")
async def restore(
    request: Request,
    annotation_id: str,
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    chart_theme = _theme(request, db, settings_service, theme)
    return await _review(request, db, user, service, annotation_id, "restore", chart_theme)


@router.post("/api/chart/annotations/{annotation_id}/edit")
async def edit(
    request: Request,
    annotation_id: str,
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    chart_theme = _theme(request, db, settings_service, theme)
    try:
        body = await _body(request)
        # Anywhere in the body, not only in the points: a viewport patch would
        # store screen fractions instead of prices.
        reject_viewport_keys(body)
        item = await service.edit(
            db,
            user.id,
            annotation_id,
            body.get("version"),
            body.get("points"),
            drawing=body.get("drawing"),
        )
    except ChartError as exc:
        return _error(exc, theme=chart_theme)
    return _json(with_native(item, theme=chart_theme, show_rejected=True))


@router.delete("/api/chart/annotations/{annotation_id}")
def delete_annotation(
    request: Request,
    annotation_id: str,
    version: int = Query(..., ge=0),
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        item = service.delete(db, user.id, annotation_id, version)
    except ChartError as exc:
        return _error(exc, theme=_theme(request, db, settings_service, theme))
    return _json(item)


# Pinned indicators.


@router.get("/api/chart/indicators")
def list_chart_indicators(
    request: Request,
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    timeframe: str | None = Query(None, max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    indicators: IndicatorService = Depends(get_indicator_service),
) -> Response:
    try:
        items = chart_indicator_service.list_indicators(
            db, user.id, symbol, exchange, timeframe, catalog=indicators.catalog
        )
    except ChartError as exc:
        return _error(exc)
    return _json({"indicators": items})


@router.post("/api/chart/indicators")
async def add_chart_indicator(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    indicators: IndicatorService = Depends(get_indicator_service),
) -> Response:
    try:
        body = await _body(request)
        item = chart_indicator_service.add_indicator(
            db,
            user.id,
            body.get("symbol"),
            body.get("exchange"),
            body.get("name"),
            body.get("params"),
            scope_timeframe=body.get("scope_timeframe"),
            catalog=indicators.catalog,
        )
    except ChartError as exc:
        return _error(exc)
    return _json(item, status_code=201)


@router.delete("/api/chart/indicators/{indicator_id}")
def delete_chart_indicator(
    indicator_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        chart_indicator_service.delete_indicator(db, user.id, indicator_id)
    except ChartError as exc:
        return _error(exc)
    return _json({"deleted": indicator_id})


@router.get("/api/chart/indicators/{indicator_id}/series")
async def chart_indicator_series(
    request: Request,
    indicator_id: int,
    timeframe: str | None = Query(None, max_length=16),
    start: str | None = Query(None, alias="from", max_length=16),
    end: str | None = Query(None, alias="to", max_length=16),
    bars: int | None = Query(None, ge=1, le=5000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    indicators: IndicatorService = Depends(get_indicator_service),
) -> Response:
    try:
        result = await chart_indicator_service.indicator_series(
            db,
            user.id,
            indicator_id,
            indicators,
            timeframe=timeframe,
            from_ts=parse_bound(start, end=False),
            to_ts=parse_bound(end, end=True),
            bars=bars,
        )
    except ChartError as exc:
        return _error(exc)
    except BarsRequestError as exc:
        return _json({"detail": str(exc), "error_type": "invalid_request"}, status_code=400)
    except IndicatorError as exc:
        status = _INDICATOR_STATUS.get(exc.error_type, 502)
        return _json({"detail": str(exc), "error_type": exc.error_type}, status_code=status)
    return _json(result)
