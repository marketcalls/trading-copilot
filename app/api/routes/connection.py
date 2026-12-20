"""OpenAlgo connection test (POST /settings/openalgo/test) and history probe.

Both return the partials/_conn_result.html fragment for an HTMX swap. The
Settings page triggers them with, for example:

    <button hx-post="/settings/openalgo/test" hx-target="#conn-result"
            hx-swap="outerHTML">Test connection</button>
    <div id="conn-result"></div>

This module also owns the gateway lifecycle: ``on_startup`` builds the one
``DataGateway`` and the ``OhlcvService`` and subscribes them to key and host
changes; ``on_shutdown`` closes the client. Tests may preset
``app.state.openalgo_client_factory``, ``app.state.openalgo_rate_limits`` and
``app.state.copilot_clock`` before the app starts to avoid network and sleeps.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.adapters.openalgo.gateway import DataGateway, DbCredentialSource
from app.adapters.openalgo.ratelimit import RateLimiter
from app.api.deps import get_current_user, get_db, get_secrets_service, get_settings_service
from app.core.markets import interval_display
from app.db.models import User
from app.services import connection_service
from app.services.ohlcv_service import OhlcvService
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService
from app.services.settings_service import SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

GROUP_LABELS: dict[str, str] = {
    "seconds": "Seconds",
    "minutes": "Minutes",
    "hours": "Hours",
    "days": "Days",
    "weeks": "Weeks",
    "months": "Months",
}


# Lifecycle hooks, called by the app lifespan (see app/api/routes/__init__.py).


async def on_startup(app: FastAPI) -> None:
    state = app.state
    source = DbCredentialSource(
        state.session_factory, state.secrets_service, state.settings_service
    )
    gateway = DataGateway(
        source,
        limiter=RateLimiter(getattr(state, "openalgo_rate_limits", None)),
        client_factory=getattr(state, "openalgo_client_factory", None),
    )
    state.gateway = gateway
    settings = getattr(state, "settings", None)
    state.ohlcv_service = OhlcvService(
        gateway,
        clock=getattr(state, "copilot_clock", None),
        history_floor=getattr(settings, "history_floor", None),
    )

    def on_secret_change(name: str) -> None:
        if name == OPENALGO_API_KEY:
            gateway.invalidate()

    def on_setting_change(key: str, _value: Any) -> None:
        if key == "openalgo_host":
            gateway.invalidate()

    state.secrets_service.subscribe(on_secret_change)
    state.settings_service.subscribe(on_setting_change)


async def on_shutdown(app: FastAPI) -> None:
    gateway: DataGateway | None = getattr(app.state, "gateway", None)
    if gateway is not None:
        await gateway.aclose()


# Dependencies shared with the timeframes and bars routes.


def get_gateway(request: Request) -> DataGateway:
    return request.app.state.gateway  # type: ignore[no-any-return]


def get_ohlcv_service(request: Request) -> OhlcvService:
    return request.app.state.ohlcv_service  # type: ignore[no-any-return]


# Routes.


@router.post("/settings/openalgo/test", response_class=HTMLResponse)
async def connection_test(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    gateway: DataGateway = Depends(get_gateway),
    settings_service: SettingsService = Depends(get_settings_service),
    secrets_service: SecretsService = Depends(get_secrets_service),
) -> HTMLResponse:
    result = await connection_service.run_connection_test(
        db, gateway, settings_service, secrets_service, clock=_clock(request)
    )
    groups = [
        (GROUP_LABELS[name], [interval_display(code) for code in codes])
        for name, codes in result.groups.items()
    ]
    return render(
        request,
        "partials/_conn_result.html",
        {"mode": "test", "result": result, "groups": groups},
    )


@router.post("/settings/openalgo/probe", response_class=HTMLResponse)
async def history_probe(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    gateway: DataGateway = Depends(get_gateway),
    settings_service: SettingsService = Depends(get_settings_service),
    secrets_service: SecretsService = Depends(get_secrets_service),
) -> HTMLResponse:
    probe = await connection_service.history_probe(
        db, gateway, settings_service, secrets_service, clock=_clock(request)
    )
    return render(request, "partials/_conn_result.html", {"mode": "probe", "probe": probe})


def _clock(request: Request) -> Any:
    clock = getattr(request.app.state, "copilot_clock", None)
    return clock or connection_service.default_clock
