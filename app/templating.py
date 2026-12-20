"""The shared Jinja2 environment and a ``render`` helper for routes.

Templates get these globals: ``csrf_token(request)``, ``pop_flashes(request)``
and ``interval_display(code)``. ``render`` adds ``current_user``, ``theme``
and ``active_nav`` to every context so base.html can draw the shell.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi.templating import Jinja2Templates
from starlette.requests import Request
from starlette.responses import HTMLResponse

from app.core.csrf import get_csrf_token
from app.core.flash import FlashMessage
from app.core.flash import pop_flashes as _pop_flashes
from app.core.markets import interval_display

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _csrf_token(request: Request) -> str:
    return get_csrf_token(request.session)


def _flashes(request: Request) -> list[FlashMessage]:
    return _pop_flashes(request.session)


templates.env.globals["csrf_token"] = _csrf_token
templates.env.globals["pop_flashes"] = _flashes
templates.env.globals["interval_display"] = interval_display


def _theme_for(request: Request) -> str:
    """Theme preference; falls back to "system" if the DB is not reachable."""
    cached = getattr(request.state, "theme", None)
    if isinstance(cached, str):
        return cached
    factory = getattr(request.app.state, "session_factory", None)
    service = getattr(request.app.state, "settings_service", None)
    if factory is None or service is None:
        return "system"
    try:
        with factory() as db:
            theme = str(service.theme(db))
    except Exception:  # rendering an error page must not fail on the DB
        logger.exception("Could not read the theme preference")
        theme = "system"
    request.state.theme = theme
    return theme


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    active_nav: str | None = None,
) -> HTMLResponse:
    """Render a template with the standard shell context."""
    ctx: dict[str, Any] = {
        "current_user": getattr(request.state, "user", None),
        "theme": _theme_for(request),
        "active_nav": active_nav,
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code, headers=headers)
