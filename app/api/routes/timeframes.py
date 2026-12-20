"""Timeframes page, discovery and the custom timeframe builder.

- GET /timeframes: the page, or JSON (``Accept: application/json`` without
  text/html, or ``?format=json``).
- POST /timeframes/rediscover: run broker discovery again.
- GET /timeframes/custom/validate?code=75m: parse a code and show the
  chosen base and rule (HTMX fragment for live validation, or JSON). Reads
  the database only, never OpenAlgo.
- POST /timeframes/custom (field ``code``): save a custom timeframe.
- POST /timeframes/custom/preview (``code``, ``symbol``, ``exchange``):
  build bars for a code without saving it. POST, not GET, because it may
  call OpenAlgo and so must carry the CSRF token.
- POST /timeframes/custom/{code}/delete (forms) and
  DELETE /timeframes/custom/{code} (JSON): remove a custom timeframe.

Every endpoint answers JSON when asked (see ``wants_json``); JSON bodies
are accepted as well as form fields.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import DataGateway
from app.api.deps import get_current_user, get_db, get_settings_service, redirect_response
from app.api.routes.connection import get_gateway, get_ohlcv_service
from app.core.flash import flash
from app.core.markets import EXCHANGES
from app.db.models import Timeframe, User
from app.services import timeframe_service
from app.services.ohlcv_service import BarsRequestError, OhlcvService, default_range
from app.services.settings_service import SettingsService
from app.services.timeframe_rules import MAX_CODE_LENGTH, CustomPlan, TimeframeRuleError
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

PREVIEW_ROWS = 30
# Generous for typed words such as "quarterly"; codes themselves are short.
MAX_INPUT_LENGTH = 32


def wants_json(request: Request) -> bool:
    if request.query_params.get("format") == "json":
        return True
    accept = request.headers.get("accept", "").lower()
    return "application/json" in accept and "text/html" not in accept


def _now(request: Request) -> datetime:
    clock = getattr(request.app.state, "copilot_clock", None)
    return clock() if clock else datetime.now(UTC)


async def _fields(request: Request) -> dict[str, str]:
    """Request fields from a JSON object or a form, as trimmed strings."""
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
        except ValueError:
            return {}
        if not isinstance(body, dict):
            return {}
        return {str(k): str(v).strip() for k, v in body.items() if isinstance(v, str | int)}
    form = await request.form()
    return {k: v.strip() for k, v in form.items() if isinstance(v, str)}


def _error(request: Request, message: str, status_code: int, error_type: str) -> Response:
    if wants_json(request):
        return JSONResponse(
            {"ok": False, "detail": message, "error_type": error_type}, status_code=status_code
        )
    flash(request.session, message, "error")
    return redirect_response(request, "/timeframes")


def _timeframe_dict(row: Timeframe) -> dict[str, Any]:
    data = timeframe_service.timeframe_to_dict(row)
    if row.source == timeframe_service.CUSTOM:
        try:
            data["description"] = timeframe_service.custom_plan_for_row(row).description
        except TimeframeRuleError as exc:
            data["description"] = None
            data["error"] = str(exc)
    return data


def _payload(db: Session, settings_service: SettingsService) -> dict[str, Any]:
    rows = timeframe_service.list_timeframes(db)
    stack = timeframe_service.stack_status(db, settings_service)
    return {
        "timeframes": [_timeframe_dict(row) for row in rows],
        "default_stack": [
            {"code": e.code, "display": e.display, "available": e.available, "source": e.source}
            for e in stack
        ],
        "missing_from_stack": timeframe_service.missing_stack_codes(db, [e.code for e in stack]),
    }


def describe_code(db: Session, code: str) -> dict[str, Any]:
    """What saving ``code`` would do, or why it cannot be saved."""
    text = code.strip()
    info: dict[str, Any] = {"input": text, "ok": False, "error": None, "exists": None}
    if not text:
        return info
    if len(text) > MAX_INPUT_LENGTH:
        info["error"] = f"a timeframe code is at most {MAX_CODE_LENGTH} characters"
        return info
    try:
        plan = timeframe_service.plan_custom(db, text)
    except TimeframeRuleError as exc:
        info["error"] = str(exc)
        return info
    info |= _plan_dict(plan)
    existing = timeframe_service.existing_conflict(db, plan.spec.code)
    if existing is not None:
        info["exists"] = existing.source
        info["error"] = (
            f"{existing.display} is already a custom timeframe"
            if existing.source == timeframe_service.CUSTOM
            else f"{existing.display} already exists as a {existing.source} timeframe"
        )
        return info
    info["ok"] = True
    return info


def _plan_dict(plan: CustomPlan) -> dict[str, Any]:
    return {
        "code": plan.spec.code,
        "display": plan.spec.display,
        "family": plan.spec.family,
        "unit": plan.spec.unit,
        "multiplier": plan.spec.multiplier,
        "base_code": plan.base_code,
        "base_bars_per_bar": plan.base_bars_per_bar,
        "rule": plan.rule,
        "session_anchor": plan.session_anchor,
        "description": plan.description,
    }


@router.get("/timeframes")
def timeframes_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
) -> Response:
    if wants_json(request):
        return JSONResponse(_payload(db, settings_service))
    test = settings_service.test_symbol(db)
    return render(
        request,
        "timeframes.html",
        {
            "timeframes": timeframe_service.list_timeframes(db),
            "custom": timeframe_service.list_timeframes(db, source=timeframe_service.CUSTOM),
            "stack": timeframe_service.stack_status(db, settings_service),
            "last_check": settings_service.get(db, "last_connection_check"),
            "has_bases": bool(timeframe_service.available_broker_codes(db)),
            "symbol": test.symbol,
            "exchange": test.exchange,
            "exchanges": EXCHANGES,
            "info": None,
        },
        active_nav="timeframes",
    )


@router.post("/timeframes/rediscover")
async def rediscover(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    gateway: DataGateway = Depends(get_gateway),
    settings_service: SettingsService = Depends(get_settings_service),
) -> Response:
    try:
        result = await timeframe_service.discover(db, gateway, settings_service)
    except GatewayError as exc:
        if wants_json(request):
            return JSONResponse({"ok": False, **exc.to_dict()}, status_code=502)
        flash(request.session, f"Discovery failed ({exc.error_type}): {exc.message}", "error")
        return redirect_response(request, "/timeframes")

    if wants_json(request):
        return JSONResponse({"ok": True, **result.to_dict(), **_payload(db, settings_service)})
    summary = f"Discovered {len(result.broker_codes)} broker timeframes"
    if result.resampled_codes:
        summary += f"; {' and '.join(result.resampled_codes)} resampled from D"
    flash(request.session, summary + ".", "success")
    if result.missing_from_stack:
        flash(
            request.session,
            "Default stack entries not available: " + ", ".join(result.missing_from_stack),
            "warning",
        )
    return redirect_response(request, "/timeframes")


@router.get("/timeframes/custom/validate")
def validate_custom(
    request: Request,
    code: str = Query("", max_length=MAX_INPUT_LENGTH),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    info = describe_code(db, code)
    if wants_json(request):
        return JSONResponse(info)
    return render(request, "partials/_tf_validate.html", {"info": info})


@router.post("/timeframes/custom")
async def create_custom(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    code = (await _fields(request)).get("code", "")
    if len(code) > MAX_INPUT_LENGTH:
        return _error(request, "timeframe code is too long", 400, "invalid_request")
    try:
        row = timeframe_service.create_custom_timeframe(db, code)
    except timeframe_service.TimeframeExistsError as exc:
        return _error(request, str(exc), 409, "exists")
    except TimeframeRuleError as exc:
        return _error(request, str(exc), 400, "invalid_request")
    if wants_json(request):
        return JSONResponse({"ok": True, "timeframe": _timeframe_dict(row)}, status_code=201)
    flash(
        request.session,
        f"Custom timeframe {row.display} saved, built from {row.base_code}.",
        "success",
    )
    return redirect_response(request, "/timeframes")


@router.post("/timeframes/custom/preview")
async def preview_custom(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: OhlcvService = Depends(get_ohlcv_service),
    settings_service: SettingsService = Depends(get_settings_service),
) -> Response:
    fields = await _fields(request)
    test = settings_service.test_symbol(db)
    code = fields.get("code", "")[:MAX_INPUT_LENGTH]
    symbol = fields.get("symbol") or test.symbol
    exchange = fields.get("exchange") or test.exchange
    context: dict[str, Any] = {"error": None, "result": None, "plan": None}
    status = 200
    try:
        plan = timeframe_service.plan_custom(db, code)
        context["plan"] = plan
        from_ts, to_ts = default_range(plan.spec.code, _now(request))
        result = await service.preview_custom(
            db,
            symbol,
            exchange,
            plan,
            from_ts,
            to_ts,
            request_id=getattr(request.state, "request_id", None),
        )
    except (TimeframeRuleError, BarsRequestError) as exc:
        context["error"] = {"error_type": "invalid_request", "message": str(exc)}
        status = 400
        if wants_json(request):
            return JSONResponse({"ok": False, "detail": str(exc), **context["error"]}, status)
        return render(request, "partials/_tf_preview.html", context)

    if wants_json(request):
        return JSONResponse(
            {
                "ok": True,
                **_plan_dict(plan),
                "symbol": result.key.symbol,
                "exchange": result.key.exchange,
                "from": result.from_ts,
                "to": result.to_ts,
                "bars": result.bars,
                "last_incomplete": result.last_incomplete,
                "partial": result.partial,
                "openalgo_calls": result.stats.openalgo_calls,
                "errors": result.stats.errors,
            }
        )
    newest = list(reversed(result.bars[-PREVIEW_ROWS:]))
    context.update(
        {
            "result": result,
            "rows": [{**bar, "label": _label(bar["time"], plan)} for bar in newest],
            "total_bars": len(result.bars),
            "truncated_count": sum(1 for bar in result.bars if bar.get("session_truncated")),
            "range_from": exchanges.ist_date(result.from_ts).isoformat(),
            "range_to": exchanges.ist_date(result.to_ts).isoformat(),
        }
    )
    if result.stats.errors:
        context["error"] = result.stats.errors[0]
    return render(request, "partials/_tf_preview.html", context)


def _label(ts: int, plan: CustomPlan) -> str:
    local = datetime.fromtimestamp(ts, tz=UTC).astimezone(exchanges.IST)
    if plan.spec.is_intraday:
        return local.strftime("%Y-%m-%d %H:%M")
    return local.date().isoformat()


async def _delete(request: Request, db: Session, code: str) -> Response:
    if len(code) > MAX_INPUT_LENGTH:
        return _error(request, "timeframe code is too long", 400, "invalid_request")
    try:
        deleted = timeframe_service.delete_custom_timeframe(db, code)
    except timeframe_service.TimeframeNotFoundError as exc:
        return _error(request, str(exc), 404, "not_found")
    except TimeframeRuleError as exc:
        return _error(request, str(exc), 400, "invalid_request")
    if wants_json(request):
        return JSONResponse({"ok": True, "deleted": deleted})
    flash(request.session, f"Custom timeframe {deleted} deleted.", "success")
    return redirect_response(request, "/timeframes")


@router.post("/timeframes/custom/{code}/delete")
async def delete_custom_form(
    request: Request,
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _delete(request, db, code)


@router.delete("/timeframes/custom/{code}")
async def delete_custom(
    request: Request,
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _delete(request, db, code)
