"""First-run admin setup: GET/POST /setup.

Reachable only while the users table is empty (the GuardMiddleware sends
every other path here until then). Once an admin exists both routes answer
404, so setup cannot be replayed to take over the account.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_db, get_password_hasher, require_setup_pending
from app.core.flash import flash
from app.core.security import PasswordHasher
from app.core.sessions import start_user_session
from app.services import setup_service
from app.services.setup_service import SETUP_MIN_PASSWORD_LENGTH
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

AFTER_SETUP_URL = "/settings?tab=secrets"


def _page(
    request: Request,
    *,
    username: str = "",
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "setup.html",
        {
            "username": username,
            "errors": errors or {},
            "min_password_length": SETUP_MIN_PASSWORD_LENGTH,
        },
        status_code=status_code,
    )


@router.get("/setup", response_class=HTMLResponse, dependencies=[Depends(require_setup_pending)])
def setup_form(request: Request) -> HTMLResponse:
    return _page(request)


@router.post("/setup", dependencies=[Depends(require_setup_pending)])
def setup_submit(
    request: Request,
    # Plain str with defaults: FastAPI's 422 body echoes submitted values,
    # which must never happen for a password field.
    username: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
    db: Session = Depends(get_db),
    hasher: PasswordHasher = Depends(get_password_hasher),
) -> Response:
    try:
        user = setup_service.create_admin(
            db, hasher, username=username, password=password, confirm=confirm
        )
    except setup_service.SetupValidationError as exc:
        return _page(request, username=username.strip(), errors=exc.errors, status_code=400)
    except setup_service.SetupAlreadyDoneError:
        raise HTTPException(status_code=404) from None

    request.app.state.setup_complete = True
    start_user_session(request.session, user.id, user.session_epoch)
    flash(
        request.session,
        "Admin account created. Add your OpenAlgo API key to connect to market data.",
        "success",
    )
    return RedirectResponse(AFTER_SETUP_URL, status_code=303)
