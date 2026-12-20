"""Indicator catalogue page and compute API.

- GET /indicators: the catalogue page; HTMX requests targeting the list get
  only the list (search and category filter), JSON clients
  (``Accept: application/json`` or ``?format=json``) get
  {categories, indicators}.
- GET /indicators/form-params?name=: the parameter fields of the compute form.
- GET /indicators/{name}: describe one indicator (JSON, HTMX fragment or page).
- POST /indicators/compute: JSON body {symbol, exchange, timeframe, name,
  params, from, to, bars} or a batch {.., specs: [{name, params, id}]};
  the HTMX form posts form fields and gets the last values as a table.
- POST /indicators/rebuild: rebuild the catalogue from the SDK (on demand).

The catalogue is built once per process at startup (on_startup below) and
mirrored into the indicators table.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.api.deps import get_current_user, get_db, get_settings_service, redirect_response
from app.api.routes.bars import parse_bound
from app.api.routes.timeframes import wants_json
from app.core.flash import flash
from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, EXCHANGES, interval_display
from app.db.models import User
from app.services import indicator_catalog, timeframe_service
from app.services.indicator_catalog import IndicatorCatalog
from app.services.indicator_params import IndicatorError, UnknownIndicatorError
from app.services.indicator_service import (
    IndicatorService,
    describe_indicator,
    list_categories,
    list_indicators,
    timeframe_unit,
)
from app.services.indicator_spec import IndicatorSpec
from app.services.ohlcv_service import BarsRequestError
from app.services.settings_service import SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

TABLE_ROWS: Final = 20
FORM_BARS: Final = 200
PARAM_PREFIX: Final = "p."
DEFAULT_FORM_INDICATOR: Final = "rsi"

_STATUS_BY_ERROR: Final[dict[str, int]] = {
    "unknown_indicator": 404,
    "invalid_params": 400,
    "invalid_request": 400,
    "indicator_unavailable": 409,
    "compute_error": 422,
}


# Lifecycle hooks (see app/api/routes/__init__.py).


async def on_startup(app: FastAPI) -> None:
    try:
        catalog = await asyncio.to_thread(indicator_catalog.get_catalog)
    except Exception:
        # A broken SDK must not take the whole app down: charts and data
        # still work, and the indicators page shows the error.
        logger.exception("Indicator catalogue could not be built")
        app.state.indicator_catalog = None
        return
    app.state.indicator_catalog = catalog
    _sync(app, catalog)


def _sync(app: FastAPI, catalog: IndicatorCatalog) -> None:
    try:
        with app.state.session_factory() as db:
            indicator_catalog.sync_to_db(db, catalog)
    except Exception:
        logger.exception("Indicator catalogue could not be saved to the database")


# Dependencies.


def get_catalog(request: Request) -> IndicatorCatalog:
    catalog = getattr(request.app.state, "indicator_catalog", None)
    if catalog is None:
        # Startup failed or ran before this module was registered: build now.
        catalog = indicator_catalog.get_catalog()
        request.app.state.indicator_catalog = catalog
    return catalog  # type: ignore[no-any-return]


def get_indicator_service(
    request: Request, catalog: IndicatorCatalog = Depends(get_catalog)
) -> IndicatorService:
    # Built per request: the OHLCV service lives on app.state and the
    # indicator service holds no state of its own.
    return IndicatorService(
        request.app.state.ohlcv_service,
        catalog,
        clock=getattr(request.app.state, "copilot_clock", None),
    )


def _error(message: str, error_type: str, status_code: int) -> JSONResponse:
    return JSONResponse({"detail": message, "error_type": error_type}, status_code=status_code)


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


# Catalogue page.


def _timeframe_choices(db: Session) -> list[tuple[str, str]]:
    rows = timeframe_service.list_timeframes(db, available_only=True)
    if rows:
        return [(row.code, row.display) for row in rows]
    return [(c, interval_display(c)) for c in BROKER_INTERVALS if c not in DB_ONLY_INTERVALS]


def _grouped(catalog: IndicatorCatalog) -> list[dict[str, Any]]:
    """Indicators by category, for the form's optgroups."""
    groups = []
    for key, label in catalog.categories:
        specs = [s for s in catalog.specs.values() if s.category == key]
        groups.append({"key": key, "label": label, "specs": specs})
    return groups


def _list_context(
    catalog: IndicatorCatalog, category: str | None, search: str | None
) -> dict[str, Any]:
    keys = [key for key, _label in catalog.categories]
    category = category if category in keys else None
    return {
        "specs": catalog.search(category, search),
        "category": category or "",
        "search": search or "",
        "category_label": catalog.category_label,
        "total": len(catalog.specs),
    }


@router.get("/indicators")
def indicators_page(
    request: Request,
    category: str | None = Query(None, max_length=32),
    search: str | None = Query(None, alias="q", max_length=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    catalog: IndicatorCatalog = Depends(get_catalog),
    settings_service: SettingsService = Depends(get_settings_service),
) -> Response:
    if wants_json(request):
        try:
            items = list_indicators(category, search, catalog=catalog)
        except IndicatorError as exc:
            return _error(str(exc), exc.error_type, 400)
        return JSONResponse(
            {
                "sdk_version": catalog.sdk_version,
                "categories": list_categories(catalog=catalog),
                "indicators": items,
            }
        )
    context = _list_context(catalog, category, search)
    if _is_htmx(request) and request.headers.get("hx-target") == "ind-list":
        return render(request, "partials/_indicator_list.html", context)
    return _page(request, db, catalog, settings_service, context, DEFAULT_FORM_INDICATOR)


def _page(
    request: Request,
    db: Session,
    catalog: IndicatorCatalog,
    settings_service: SettingsService,
    context: dict[str, Any],
    selected: str,
) -> HTMLResponse:
    test = settings_service.test_symbol(db)
    choices = _timeframe_choices(db)
    codes = [code for code, _ in choices]
    spec = catalog.specs.get(selected) or next(iter(catalog.specs.values()), None)
    return render(
        request,
        "indicators.html",
        {
            **context,
            "categories": list_categories(catalog=catalog),
            "groups": _grouped(catalog),
            "selected": spec,
            "symbol": test.symbol,
            "exchange": test.exchange,
            "exchanges": EXCHANGES,
            "timeframes": choices,
            "selected_tf": "D" if "D" in codes else (codes[0] if codes else "D"),
            "form_bars": FORM_BARS,
            "param_prefix": PARAM_PREFIX,
            "sdk_version": catalog.sdk_version,
            "problems": catalog.problems,
        },
        active_nav="indicators",
    )


@router.get("/indicators/form-params", response_class=HTMLResponse)
def form_params(
    request: Request,
    name: str = Query(..., max_length=64),
    user: User = Depends(get_current_user),
    catalog: IndicatorCatalog = Depends(get_catalog),
) -> HTMLResponse:
    try:
        spec = catalog.get(name)
    except UnknownIndicatorError as exc:
        return render(
            request,
            "partials/_indicator_params.html",
            {"spec": None, "error": str(exc), "param_prefix": PARAM_PREFIX},
            status_code=404,
        )
    return render(
        request,
        "partials/_indicator_params.html",
        {"spec": spec, "error": None, "param_prefix": PARAM_PREFIX},
    )


@router.post("/indicators/rebuild")
async def rebuild(
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    catalog = await asyncio.to_thread(indicator_catalog.rebuild_catalog)
    request.app.state.indicator_catalog = catalog
    _sync(request.app, catalog)
    unavailable = [s.name for s in catalog.specs.values() if not s.available]
    if wants_json(request):
        return JSONResponse(
            {
                "ok": not catalog.problems,
                "count": len(catalog.specs),
                "unavailable": unavailable,
                "problems": catalog.problems,
            }
        )
    message = f"Indicator catalogue rebuilt: {len(catalog.specs)} indicators"
    if unavailable:
        message += f", unavailable on this build: {', '.join(unavailable)}"
    flash(request.session, message + ".", "warning" if catalog.problems else "success")
    return redirect_response(request, "/indicators")


# Compute.


@router.post("/indicators/compute")
async def compute(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: IndicatorService = Depends(get_indicator_service),
) -> Response:
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "application/json":
        return await _compute_json(request, db, service)
    return await _compute_form(request, db, service)


async def _compute_json(request: Request, db: Session, service: IndicatorService) -> Response:
    try:
        body = await request.json()
    except ValueError:
        return _error("body must be JSON", "invalid_request", 400)
    if not isinstance(body, dict):
        return _error("body must be a JSON object", "invalid_request", 400)
    request_id = getattr(request.state, "request_id", None)
    try:
        symbol, exchange, timeframe = _series_fields(body)
        from_ts = _bound(body.get("from"), end=False)
        to_ts = _bound(body.get("to"), end=True)
        bars = body.get("bars")
        if "specs" in body:
            specs = body["specs"]
            if not isinstance(specs, list):
                return _error("specs must be a list", "invalid_request", 400)
            result = await service.compute_indicators_batch(
                db, symbol, exchange, timeframe, specs, from_ts, to_ts, bars, request_id=request_id
            )
        else:
            name = body.get("name", body.get("indicator"))
            if not isinstance(name, str) or not name:
                return _error("name is required", "invalid_request", 400)
            params = body.get("params") or {}
            if not isinstance(params, dict):
                return _error("params must be an object", "invalid_request", 400)
            result = await service.compute_indicator(
                db,
                symbol,
                exchange,
                timeframe,
                name,
                params,
                from_ts,
                to_ts,
                bars,
                request_id=request_id,
            )
    except BarsRequestError as exc:
        return _error(str(exc), "invalid_request", 400)
    except IndicatorError as exc:
        return _error(str(exc), exc.error_type, _STATUS_BY_ERROR.get(exc.error_type, 502))
    except (ValueError, ArithmeticError) as exc:
        # Safety net for a caller value that slipped past validation (an int
        # digit limit, an overflow): a bad request, not a server error.
        logger.warning("Indicator request rejected: %s", type(exc).__name__)
        return _error(f"invalid request: {exc}", "invalid_request", 400)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _series_fields(body: dict[str, Any]) -> tuple[str, str, str]:
    values = []
    for key, alias in (("symbol", None), ("exchange", None), ("timeframe", "interval")):
        value = body.get(key, body.get(alias) if alias else None)
        if not isinstance(value, str) or not value.strip():
            raise BarsRequestError(f"{key} is required")
        values.append(value.strip())
    return values[0], values[1], values[2]


def _bound(value: Any, *, end: bool) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise BarsRequestError("from and to must be epoch seconds or YYYY-MM-DD")
    if isinstance(value, int):
        return value
    return parse_bound(str(value), end=end)


def form_params_to_values(fields: dict[str, str], spec: IndicatorSpec | None) -> dict[str, Any]:
    """Parameter fields of the compute form as validate_params input.

    An empty field means "use the SDK default", except for a nullable
    parameter whose SDK default is not None: there the "(none)" choice is a
    real value (vwap's anchor, default Session, set to none for a running
    VWAP on D, W and M bars), so it is sent as None.
    """
    params: dict[str, Any] = {}
    for key, value in fields.items():
        if not key.startswith(PARAM_PREFIX):
            continue
        pname = key[len(PARAM_PREFIX) :]
        if value.strip() != "":
            params[pname] = value
            continue
        param = spec.param(pname) if spec is not None else None
        if param is not None and param.nullable and param.default is not None:
            params[pname] = None
    return params


async def _compute_form(request: Request, db: Session, service: IndicatorService) -> Response:
    form = await request.form()
    fields = {key: value for key, value in form.items() if isinstance(value, str)}
    name = fields.get("name", "").strip()
    context: dict[str, Any] = {"error": None, "result": None}
    try:
        spec = service.catalog.specs.get(name.lower())
        params = form_params_to_values(fields, spec)
        bars = int(fields.get("bars") or FORM_BARS)
        result = await service.compute_indicator(
            db,
            fields.get("symbol", ""),
            fields.get("exchange", ""),
            fields.get("timeframe", ""),
            name,
            params,
            bars=bars,
            request_id=getattr(request.state, "request_id", None),
        )
    except (ValueError, ArithmeticError) as exc:
        # BarsRequestError and every IndicatorError are ValueErrors; so is a
        # non-numeric bars field. ArithmeticError covers an overflowing one.
        error_type = getattr(exc, "error_type", "invalid_request")
        context["error"] = {"error_type": error_type, "message": str(exc)}
        return render(request, "partials/_indicator_result.html", context, status_code=400)
    context.update(_result_context(db, result))
    return render(request, "partials/_indicator_result.html", context)


def _result_context(db: Session, result: dict[str, Any]) -> dict[str, Any]:
    unit, _multiplier = timeframe_unit(db, result["timeframe"])
    intraday = unit in ("second", "minute", "hour")
    names = list(result["outputs"])
    times = result["time"]
    rows = []
    for index in range(len(times) - 1, max(-1, len(times) - 1 - TABLE_ROWS), -1):
        rows.append(
            {
                "label": _bar_label(times[index], intraday),
                "cells": [result["outputs"][n][index] for n in names],
            }
        )
    return {
        "result": result,
        "names": names,
        "rows": rows,
        "timeframe_label": interval_display(result["timeframe"]),
    }


def _bar_label(ts: int, intraday: bool) -> str:
    local = datetime.fromtimestamp(ts, tz=UTC).astimezone(exchanges.IST)
    return local.strftime("%Y-%m-%d %H:%M") if intraday else local.date().isoformat()


# Describe (declared last: the path parameter would shadow /form-params).


@router.get("/indicators/{name}")
def indicator_detail(
    request: Request,
    name: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    catalog: IndicatorCatalog = Depends(get_catalog),
    settings_service: SettingsService = Depends(get_settings_service),
) -> Response:
    try:
        data = describe_indicator(name, catalog=catalog)
    except UnknownIndicatorError as exc:
        if wants_json(request) or _is_htmx(request):
            return _error(str(exc), exc.error_type, 404)
        flash(request.session, str(exc), "error")
        return redirect_response(request, "/indicators")
    if wants_json(request):
        return JSONResponse(data)
    spec = catalog.get(name)
    if _is_htmx(request):
        return render(
            request,
            "partials/_indicator_detail.html",
            {"spec": spec, "category_label": catalog.category_label},
        )
    context = _list_context(catalog, None, None)
    return _page(request, db, catalog, settings_service, context, spec.name)
