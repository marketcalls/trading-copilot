"""Dashboard shell (GET /).

Phase 1 shows status only: last connection check, whether an OpenAlgo key is
stored (fingerprint only), how many timeframes are available, and links to
the working pages. The Data check page is served by the data feature.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, get_secrets_service, get_settings_service
from app.api.routes import workspace
from app.db.models import User
from app.db.repositories import timeframes as timeframes_repo
from app.services import timeframe_service
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService
from app.services.settings_service import SettingsService
from app.templating import render

router = APIRouter()
# The chart workspace page lives in its own module; it rides on this router
# so the route registry (and its test) stays unchanged.
router.include_router(workspace.router)


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    prefs_service: SettingsService = Depends(get_settings_service),
    secrets: SecretsService = Depends(get_secrets_service),
) -> HTMLResponse:
    prefs = prefs_service.get_all(db)
    available = timeframes_repo.list_all(db, available_only=True)
    missing_from_stack = timeframe_service.missing_stack_codes(db, prefs.default_tf_stack)
    return render(
        request,
        "dashboard.html",
        {
            "prefs": prefs,
            "check": prefs.last_connection_check,
            # SecretInfo only: fingerprint and timestamps, never the value.
            "key_info": secrets.info(db, OPENALGO_API_KEY),
            "timeframe_count": len(available),
            "missing_from_stack": missing_from_stack,
        },
        active_nav="dashboard",
    )
