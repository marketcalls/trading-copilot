"""The Learning page and its HTML partials (Phase 7).

Pages and partials (HTML, all behind login, all GET, so no CSRF):

- GET /learning?tab=proposals|best-practices|memories|runs: the page with the
  tab strip and the active tab rendered on the server (works without JS).
- GET /learning/tabs/{tab}: the tab strip plus one tab's panel, swapped in by
  HTMX when a tab is picked.
- GET /learning/partials/proposals/{id}: one proposal card, re-rendered after
  an approve, edit or reject, and inserted live while a reflection streams.
- GET /learning/partials/best-practices/{id}: one best practice card.
- GET /learning/partials/best-practices/{id}/versions: its version history
  with a line diff between versions.
- GET /learning/partials/memories/{id}: one memory, after an edit.
- GET /learning/partials/runs: the run history, after a reflection run ends.
- GET /learning/best-practices/export.md and /learning/best-practices/{id}/export.md:
  Markdown downloads.

The actions themselves (approve, edit then approve, reject, enable, disable,
memory edit and delete, undo) are the JSON API of app/api/routes/learning.py
(reflect is learning_reflect.py);
the browser calls them from static/js/learning/ and then fetches the partials
above, so all model and user text is escaped by Jinja on the server.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.api import learning_views as views
from app.api.deps import get_app_settings, get_current_user, get_db
from app.config import Settings
from app.db.models import BestPractice, User
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
TABS: Final[tuple[tuple[str, str], ...]] = (
    ("proposals", "Proposals"),
    ("best-practices", "Best practices"),
    ("memories", "Memories"),
    ("lessons", "Lessons"),
    ("runs", "Reflection runs"),
)
PANEL_TABS: Final = frozenset(key for key, _ in TABS if key != "lessons")
DEFAULT_TAB: Final = "proposals"
MEMORIES_UNAVAILABLE: Final = (
    "The memory store could not be read. Check the logs and reload the tab."
)


def _tab_context(tab: str, db: Session, user: User, settings: Settings) -> dict[str, Any]:
    """The active tab's template context."""
    if tab == "best-practices":
        return views.best_practices_tab(db, user.id)
    if tab == "memories":
        return _memories_context(db, settings)
    if tab == "runs":
        return views.runs_tab(db)
    return views.proposals_tab(db, user.id)


def _memory_store(settings: Settings) -> Any:
    # Imported here: the store pulls in Agno, which only this tab needs.
    from app.services.learning import memory_store

    return memory_store, memory_store.memory_store_for(settings.resolved_data_dir)


def _memories_context(db: Session, settings: Settings) -> dict[str, Any]:
    try:
        module, store = _memory_store(settings)
        items = module.list_memories(db, store)
    except Exception:
        # Agno's own table lives in a separate file; a locked or broken file
        # must not take the whole Learning page down.
        logger.exception("Could not list the approved memories")
        return {"memories": [], "memories_error": MEMORIES_UNAVAILABLE}
    memories = [m for m in (views.memory_view(item) for item in items) if m is not None]
    return {"memories": memories, "memories_error": None}


def _tabs(db: Session) -> list[tuple[str, str, int | None]]:
    pending = views.pending_count(db)
    return [
        (key, label, pending if key == "proposals" and pending else None) for key, label in TABS
    ]


def _not_found(message: str) -> HTMLResponse:
    return HTMLResponse(message, status_code=404, headers=NO_STORE)


@router.get("/learning", response_class=HTMLResponse)
def learning_page(
    request: Request,
    tab: str = Query(DEFAULT_TAB, max_length=32),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    active = tab if tab in PANEL_TABS else DEFAULT_TAB
    context = {"tab": active, "tabs": _tabs(db), **_tab_context(active, db, user, settings)}
    return render(request, "learning.html", context, headers=NO_STORE, active_nav="learning")


@router.get("/learning/tabs/{tab}", response_class=HTMLResponse)
def learning_tab(
    tab: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    if tab not in PANEL_TABS:
        return _not_found("Unknown tab.")
    context = {"tab": tab, "tabs": _tabs(db), **_tab_context(tab, db, user, settings)}
    return render(request, "partials/learning/_tabs.html", context, headers=NO_STORE)


@router.get("/learning/partials/proposals/{proposal_id}", response_class=HTMLResponse)
def proposal_card(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    view = views.proposal_detail(db, user.id, proposal_id) if views.safe_id(proposal_id) else None
    if view is None:
        return _not_found("Proposal not found.")
    return render(request, "partials/learning/_proposal_card.html", {"p": view}, headers=NO_STORE)


def _best_practice(db: Session, best_practice_id: str) -> BestPractice | None:
    if views.safe_id(best_practice_id) is None:
        return None
    return db.get(BestPractice, best_practice_id)


@router.get("/learning/partials/best-practices/{best_practice_id}", response_class=HTMLResponse)
def best_practice_card(
    best_practice_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    row = _best_practice(db, best_practice_id)
    if row is None:
        return _not_found("Best practice not found.")
    view = views.best_practice_view(db, user.id, row)
    return render(
        request, "partials/learning/_best_practice_card.html", {"bp": view}, headers=NO_STORE
    )


@router.get(
    "/learning/partials/best-practices/{best_practice_id}/versions", response_class=HTMLResponse
)
def best_practice_versions(
    best_practice_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    row = _best_practice(db, best_practice_id)
    if row is None:
        return _not_found("Best practice not found.")
    return render(
        request,
        "partials/learning/_bp_versions.html",
        {"bp_id": row.id, "versions": views.best_practice_versions(db, row.id)},
        headers=NO_STORE,
    )


@router.get("/learning/partials/memories/{memory_id}", response_class=HTMLResponse)
def memory_item(
    memory_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    if views.safe_id(memory_id) is None:
        return _not_found("Memory not found.")
    try:
        module, store = _memory_store(settings)
        item = module.get_memory(db, store, memory_id)
    except LookupError:
        # memory_store.MemoryNotFoundError is a LookupError.
        return _not_found("Memory not found.")
    except Exception:
        logger.exception("Could not read memory %s", memory_id)
        return HTMLResponse(MEMORIES_UNAVAILABLE, status_code=503, headers=NO_STORE)
    view = views.memory_view(item)
    if view is None:
        return _not_found("Memory not found.")
    return render(request, "partials/learning/_memory_item.html", {"m": view}, headers=NO_STORE)


@router.get("/learning/partials/runs", response_class=HTMLResponse)
def runs_history(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return render(
        request, "partials/learning/_runs_history.html", views.runs_tab(db), headers=NO_STORE
    )


def _markdown(text: str, filename: str) -> Response:
    return Response(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={
            **NO_STORE,
            # The name is built from [a-z0-9-] only (views.markdown_filename),
            # so it cannot break out of the header.
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.get("/learning/best-practices/export.md")
def export_all_best_practices(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    from app.services.learning import markdown

    return _markdown(markdown.export_all(db), "best-practices.md")


@router.get("/learning/best-practices/{best_practice_id}/export.md")
def export_best_practice(
    best_practice_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    # The knowledge layer owns the Markdown format (and its escaping of
    # model text); this route only picks the practice and names the file.
    from app.services.learning import best_practices, markdown

    row = _best_practice(db, best_practice_id)
    if row is None:
        return _not_found("Best practice not found.")
    text = markdown.export_markdown([best_practices.to_dict(db, row)], title=row.title)
    return _markdown(text, views.markdown_filename(row.title))
