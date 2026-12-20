"""Chart workspace: page, chart state, annotations (agent drawings) and pinned indicators.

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

Accept, reject, demo and clear-agent also take HTMX form posts from the
panel; those answer with the re-rendered panel and an
``HX-Trigger: copilot:annotations-changed`` header so the chart reloads.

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
from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, EXCHANGES, interval_display
from app.db.models import User
from app.services import timeframe_service
from app.services.chart import (
    chart_indicator_service,
    chart_settings,
    chart_state_service,
    semantics,
)
from app.services.chart.annotation_service import AnnotationService, with_native
from app.services.chart.common import series_identity, timeframe_code
from app.services.chart.errors import ChartError, ChartValidationError, ConflictError
from app.services.chart.symbols import SymbolService
from app.services.indicator_params import IndicatorError
from app.services.indicator_service import IndicatorService
from app.services.ohlcv_service import BarsRequestError
from app.services.settings_service import SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
CHANGED_EVENT: Final = "copilot:annotations-changed"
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
    return AnnotationService(
        request.app.state.ohlcv_service,
        symbols=SymbolService(getattr(request.app.state, "gateway", None), clock=clock),
        indicators=indicators,
        clock=clock,
    )


# Helpers.


def _error(exc: ChartError) -> JSONResponse:
    body: dict[str, Any] = {"detail": exc.message, "error_type": exc.error_type}
    if exc.hints:
        body["hints"] = exc.hints
    if isinstance(exc, ConflictError) and exc.current is not None:
        current = exc.current
        if "tool" in current:
            body["annotation"] = with_native(current)
        else:
            body["state"] = current
    return JSONResponse(body, status_code=exc.status_code, headers=NO_STORE)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


async def _body(request: Request) -> dict[str, Any]:
    """The request body as a dict: JSON, or form fields from an HTMX post."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
        form = await request.form()
        return {k: v for k, v in form.items() if isinstance(v, str) and k != "csrf_token"}
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ChartValidationError("request body is too large")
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


def _timeframe_choices(db: Session) -> list[tuple[str, str]]:
    rows = timeframe_service.list_timeframes(db, available_only=True)
    if rows:
        return [(row.code, row.display) for row in rows]
    return [(c, interval_display(c)) for c in BROKER_INTERVALS if c not in DB_ONLY_INTERVALS]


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
    """The review panel partial; ``changed`` adds the HX-Trigger for the chart."""
    sym, ex = series_identity(symbol, exchange)
    tf = timeframe_code(timeframe) if timeframe not in (None, "") else None
    items = service.list_annotations(db, user.id, sym, ex, tf, include_rejected=include_rejected)
    headers = dict(NO_STORE)
    if changed is not None:
        headers["HX-Trigger"] = json.dumps({CHANGED_EVENT: changed})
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


# Page.


@router.get("/workspace", response_class=HTMLResponse)
def workspace_page(
    request: Request,
    symbol: str | None = Query(None, max_length=64),
    exchange: str | None = Query(None, max_length=16),
    tf: str | None = Query(None, max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
) -> HTMLResponse:
    """The chart workspace. The page loads its data from the JSON API above."""
    test = settings_service.test_symbol(db)
    try:
        sym, ex = series_identity(symbol or test.symbol, exchange or test.exchange)
    except ChartValidationError:
        sym, ex = test.symbol, test.exchange
    state = chart_state_service.get_state(db, user.id, sym, ex)
    try:
        timeframe = timeframe_code(tf) if tf else state["timeframe"]
    except ChartValidationError:
        timeframe = state["timeframe"]
    return render(
        request,
        "workspace.html",
        {
            "symbol": sym,
            "exchange": ex,
            "timeframe": timeframe,
            "layout": state["layout"],
            "state_version": state["version"],
            "topdown_stack": settings_service.default_tf_stack(db),
            "timeframes": _timeframe_choices(db),
            "exchanges": EXCHANGES,
        },
        active_nav="workspace",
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
        return _error(exc)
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
    return _json(with_native(item, show_rejected=True))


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
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    return await _review(request, db, user, service, annotation_id, "accept")


@router.post("/api/chart/annotations/{annotation_id}/reject")
async def reject(
    request: Request,
    annotation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    return await _review(request, db, user, service, annotation_id, "reject")


@router.post("/api/chart/annotations/{annotation_id}/restore")
async def restore(
    request: Request,
    annotation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    return await _review(request, db, user, service, annotation_id, "restore")


@router.post("/api/chart/annotations/{annotation_id}/edit")
async def edit(
    request: Request,
    annotation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        body = await _body(request)
        item = await service.edit(
            db,
            user.id,
            annotation_id,
            body.get("version"),
            body.get("points"),
            drawing=body.get("drawing"),
        )
    except ChartError as exc:
        return _error(exc)
    return _json(with_native(item, show_rejected=True))


@router.delete("/api/chart/annotations/{annotation_id}")
def delete_annotation(
    annotation_id: str,
    version: int = Query(..., ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: AnnotationService = Depends(get_annotation_service),
) -> Response:
    try:
        item = service.delete(db, user.id, annotation_id, version)
    except ChartError as exc:
        return _error(exc)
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
