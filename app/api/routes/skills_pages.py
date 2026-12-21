"""The Skills library and skill detail pages, and their HTML partials (Phase 8).

Pages and partials (HTML, all behind login, all GET, so no CSRF):

- GET /skills?status=&timeframe=&tag=&q=: the library with filters, the
  "Build skills from recent learnings" panel, the import form and recent
  builder runs.
- GET /skills/{id}?from=&to=: one skill with its versions timeline, the diff
  between any two versions (computed in the browser from the data the page
  embeds), examples, replay test runs with per-lesson results, and actions.
- GET /skills/partials/card/{id}: one library card, re-rendered after an
  enable or disable and inserted live while a builder run streams drafts.
- GET /skills/partials/detail/{id}: the detail body, re-rendered after a
  test, approve, reject, roll back, enable or disable.
- GET /skills/partials/builder-runs: the builder run history, after a run.

The actions are the JSON API of the Skills services (/api/skills/...); the
browser calls them from static/js/skills/ and then fetches the partials
above, so all model and user text is escaped by Jinja on the server.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api import skills_views as views
from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
FILTER_KEYS: Final = ("status", "timeframe", "tag", "q")
UNAVAILABLE: Final = (
    "The skill tables are not available yet. Run the database migrations and reload the page."
)


def _not_found(message: str) -> HTMLResponse:
    return HTMLResponse(message, status_code=404, headers=NO_STORE)


def _unavailable() -> HTMLResponse:
    return HTMLResponse(UNAVAILABLE, status_code=503, headers=NO_STORE)


def _detail_context(
    db: Session, user: User, skill_id: str, compare_from: int | None, compare_to: int | None
) -> dict[str, Any] | None:
    if views.safe_id(skill_id) is None:
        return None
    data = views.detail(db, user.id, skill_id)
    if data is None:
        return None
    known = {v["version"] for v in data["versions"]}
    compare = dict(data["default_compare"])
    if compare_from in known:
        compare["from"] = compare_from
    if compare_to in known:
        compare["to"] = compare_to
    data["compare"] = compare
    return data


@router.get("/skills", response_class=HTMLResponse)
def skills_page(
    request: Request,
    status: str = Query("", max_length=16),
    timeframe: str = Query("", max_length=16),
    tag: str = Query("", max_length=40),
    q: str = Query("", max_length=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    context = _library_context(db, status, timeframe, tag, q)
    return render(request, "skills.html", context, headers=NO_STORE, active_nav="skills")


def _library_context(db: Session, status: str, timeframe: str, tag: str, q: str) -> dict[str, Any]:
    filters = {"status": status, "timeframe": timeframe, "tag": tag, "q": q}
    try:
        context: dict[str, Any] = views.library(db, filters)
        context["unavailable"] = None
    except views.SkillsUnavailableError:
        logger.warning("Skills page: the skill tables are missing")
        context = {
            "skills": [],
            "total": 0,
            "filter_choices": {"status": views.LIBRARY_FILTERS, "timeframes": [], "tags": []},
            "builder_runs": [],
            "unavailable": UNAVAILABLE,
        }
    context["filters"] = filters
    context["filtered"] = any(filters.values())
    return context


@router.get("/skills/partials/library", response_class=HTMLResponse)
def skill_library(
    request: Request,
    status: str = Query("", max_length=16),
    timeframe: str = Query("", max_length=16),
    tag: str = Query("", max_length=40),
    q: str = Query("", max_length=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """The library list alone, with the page's filters (refreshed after a build)."""
    context = _library_context(db, status, timeframe, tag, q)
    return render(request, "partials/skills/_library.html", context, headers=NO_STORE)


@router.get("/skills/partials/card/{skill_id}", response_class=HTMLResponse)
def skill_card(
    skill_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if views.safe_id(skill_id) is None:
        return _not_found("Skill not found.")
    try:
        item = views.library_card(db, skill_id)
    except views.SkillsUnavailableError:
        return _unavailable()
    if item is None:
        return _not_found("Skill not found.")
    return render(request, "partials/skills/_card.html", {"s": item}, headers=NO_STORE)


@router.get("/skills/partials/builder-runs", response_class=HTMLResponse)
def builder_runs(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return render(
        request,
        "partials/skills/_builder_runs.html",
        {"builder_runs": views.builder_runs(db)},
        headers=NO_STORE,
    )


@router.get("/skills/partials/detail/{skill_id}", response_class=HTMLResponse)
def skill_detail_partial(
    skill_id: str,
    request: Request,
    compare_from: int | None = Query(None, alias="from", ge=0, le=100_000),
    compare_to: int | None = Query(None, alias="to", ge=0, le=100_000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        context = _detail_context(db, user, skill_id, compare_from, compare_to)
    except views.SkillsUnavailableError:
        return _unavailable()
    if context is None:
        return _not_found("Skill not found.")
    return render(request, "partials/skills/_detail.html", context, headers=NO_STORE)


@router.get("/skills/{skill_id}", response_class=HTMLResponse)
def skill_detail_page(
    skill_id: str,
    request: Request,
    compare_from: int | None = Query(None, alias="from", ge=0, le=100_000),
    compare_to: int | None = Query(None, alias="to", ge=0, le=100_000),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        context = _detail_context(db, user, skill_id, compare_from, compare_to)
    except views.SkillsUnavailableError:
        return _unavailable()
    if context is None:
        return render(
            request,
            "skill_detail.html",
            {"missing": True},
            status_code=404,
            headers=NO_STORE,
            active_nav="skills",
        )
    context["missing"] = False
    return render(request, "skill_detail.html", context, headers=NO_STORE, active_nav="skills")
