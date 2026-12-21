"""JSON API of the Learning dashboard and per-model metrics (Phase 9).

Both routes need a login and only read (GET, so no CSRF). Filters are query
parameters, all optional, validated by app/services/metrics/filters.py:

- ``from``, ``to``: IST dates (YYYY-MM-DD), inclusive. Default: the last 30
  days (day buckets) or 26 weeks (week buckets) up to today.
- ``bucket``: hour, day or week (weeks start on Monday; hours cover at most
  7 days, for before and after views inside a day).
- ``knowledge``: ``best_practice:<id>[:<version>]`` or ``memory:<id>``, with
  ``applied`` ``with`` (default) or ``without``: only analyses that had (or
  did not have) that item applied.
- ``symbol``, ``timeframe``: the chart the analysis was about.
- ``persona``: a persona id (migration 0011).
- ``model``: ``provider:slug`` or a bare slug.

Routes:

- GET /api/metrics/dashboard: tiles, trend chart specs, rejection reasons,
  proposal outcomes, skill replay pass rates by version, and the filter
  options (``options``).
- GET /api/metrics/models: per-model comparison rows and trend chart specs.

A bad filter answers 400 ``{detail, error_type: "invalid_filter"}``.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.services.metrics import dashboard, model_metrics
from app.services.metrics.filters import FILTER_KEYS, FilterError, MetricsFilter, parse_filters

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _filters(request: Request) -> MetricsFilter:
    # Only the known keys are read; anything else in the query is ignored.
    return parse_filters({k: request.query_params.get(k) for k in FILTER_KEYS})


def _invalid(exc: FilterError) -> JSONResponse:
    return _json({"detail": str(exc), "error_type": "invalid_filter"}, status_code=400)


@router.get("/api/metrics/dashboard")
def metrics_dashboard(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JSONResponse:
    try:
        f = _filters(request)
    except FilterError as exc:
        return _invalid(exc)
    data = dashboard.build_dashboard(db, f)
    data["options"] = dashboard.filter_options(db, f)
    return _json(data)


@router.get("/api/metrics/models")
def metrics_models(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JSONResponse:
    try:
        f = _filters(request)
    except FilterError as exc:
        return _invalid(exc)
    return _json(model_metrics.build_model_metrics(db, f))
