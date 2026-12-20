"""Timeframes: GET /timeframes (HTML page, or JSON) and POST /timeframes/rediscover.

GET returns JSON when the client asks for it (``Accept: application/json``
without text/html, or ``?format=json``); browsers get the page.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import DataGateway
from app.api.deps import get_current_user, get_db, get_settings_service, redirect_response
from app.api.routes.connection import get_gateway
from app.core.flash import flash
from app.db.models import User
from app.services import timeframe_service
from app.services.settings_service import SettingsService
from app.templating import render

router = APIRouter()


def wants_json(request: Request) -> bool:
    if request.query_params.get("format") == "json":
        return True
    accept = request.headers.get("accept", "").lower()
    return "application/json" in accept and "text/html" not in accept


def _payload(db: Session, settings_service: SettingsService) -> dict[str, Any]:
    rows = timeframe_service.list_timeframes(db)
    stack = timeframe_service.stack_status(db, settings_service)
    return {
        "timeframes": [timeframe_service.timeframe_to_dict(row) for row in rows],
        "default_stack": [
            {"code": e.code, "display": e.display, "available": e.available, "source": e.source}
            for e in stack
        ],
        "missing_from_stack": timeframe_service.missing_stack_codes(db, [e.code for e in stack]),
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
    return render(
        request,
        "timeframes.html",
        {
            "timeframes": timeframe_service.list_timeframes(db),
            "stack": timeframe_service.stack_status(db, settings_service),
            "last_check": settings_service.get(db, "last_connection_check"),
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
