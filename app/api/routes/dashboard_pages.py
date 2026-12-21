"""The Learning dashboard page (Phase 9): trends and per-model quality.

- GET /learning/dashboard?from=&to=&bucket=&symbol=&timeframe=&persona=&model=

Behind login, GET only. The page is complete without JavaScript: the filter
form is a plain GET form, and tiles, tables and every chart's data table are
rendered here by Jinja (so all stored text is escaped). The browser module
static/js/metrics/dashboard.js then fetches the same numbers from
/api/metrics/... and draws the trend charts as SVG.

A bad filter re-renders the page with the default filters and the message,
with status 400, so a typo in a hand-edited URL never shows a blank page.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.services.metrics import dashboard, model_metrics
from app.services.metrics.filters import (
    FILTER_KEYS,
    FilterError,
    default_filters,
    parse_filters,
)
from app.templating import render

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}


@router.get("/learning/dashboard", response_class=HTMLResponse)
def learning_dashboard(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    error: str | None = None
    try:
        f = parse_filters({k: request.query_params.get(k) for k in FILTER_KEYS})
    except FilterError as exc:
        error = str(exc)
        f = default_filters()
    query = urlencode(f.query())
    context: dict[str, Any] = {
        "filters": f.to_dict(),
        "options": dashboard.filter_options(db, f),
        "data": dashboard.build_dashboard(db, f),
        "models": model_metrics.build_model_metrics(db, f),
        "filter_error": error,
        "dashboard_url": f"/api/metrics/dashboard?{query}",
        "models_url": f"/api/metrics/models?{query}",
    }
    return render(
        request,
        "learning_dashboard.html",
        context,
        status_code=400 if error else 200,
        headers=NO_STORE,
        active_nav="metrics",
    )
