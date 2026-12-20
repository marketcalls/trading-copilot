"""Login and logout: GET/POST /login, POST /logout.

Throttling policy: after ``MAX_FAILED_LOGINS`` consecutive failures the
account is locked for ``LOCKOUT_MINUTES``. Every further failure after a lock
expires locks it again straight away, so a guesser gets one attempt per lock
period until a successful login resets the counter. The state lives on the
user row, so restarting the app does not reset it.

Messages never say whether the username or the password was wrong.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import (
    LOGIN_PATH,
    get_db,
    get_optional_user,
    get_password_hasher,
    require_setup_done,
    safe_next_url,
)
from app.core.flash import flash
from app.core.security import MAX_PASSWORD_LENGTH, PasswordHasher
from app.core.sessions import end_user_session, start_user_session
from app.db.base import utcnow
from app.db.models import User
from app.db.repositories import users as users_repo
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
INVALID_CREDENTIALS = "Invalid username or password."


def _locked_message(locked_until: datetime, now: datetime) -> str:
    minutes = max(1, math.ceil((locked_until - now).total_seconds() / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return f"Too many failed attempts. Try again in {minutes} {unit}."


def _page(
    request: Request,
    *,
    username: str = "",
    next_url: str = "/",
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "login.html",
        {"username": username, "next_url": next_url, "error": error},
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse, dependencies=[Depends(require_setup_done)])
def login_form(
    request: Request,
    next: str = "/",
    user: User | None = Depends(get_optional_user),
) -> Response:
    next_url = safe_next_url(next)
    if user is not None:
        return RedirectResponse(next_url, status_code=303)
    # request.state.user is unset here, so the nav stays hidden.
    return _page(request, next_url=next_url)


@router.post("/login", dependencies=[Depends(require_setup_done)])
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
    hasher: PasswordHasher = Depends(get_password_hasher),
) -> Response:
    username = username.strip()
    next_url = safe_next_url(next)
    now = utcnow()

    def fail(message: str = INVALID_CREDENTIALS, status_code: int = 400) -> HTMLResponse:
        return _page(
            request,
            username=username,
            next_url=next_url,
            error=message,
            status_code=status_code,
        )

    user = users_repo.get_by_username(db, username) if username else None
    if user is None or not password or len(password) > MAX_PASSWORD_LENGTH:
        # Spend the same time as a real check so timing does not reveal
        # whether the username exists.
        hasher.dummy_verify(password[:MAX_PASSWORD_LENGTH] or "x")
        logger.info("Login failed (unknown user or empty password)")
        return fail()

    if user.locked_until is not None and user.locked_until > now:
        logger.warning("Login rejected for %s: account locked", user.username)
        return fail(_locked_message(user.locked_until, now), status_code=429)

    if not hasher.verify(user.password_hash, password):
        failures = (user.failed_logins or 0) + 1
        locked_until = (
            now + timedelta(minutes=LOCKOUT_MINUTES) if failures >= MAX_FAILED_LOGINS else None
        )
        users_repo.record_login_failure(db, user, locked_until=locked_until)
        db.commit()
        if locked_until is not None:
            logger.warning("Account %s locked after %d failed logins", user.username, failures)
            return fail(_locked_message(locked_until, now), status_code=429)
        logger.info("Login failed for %s (%d consecutive)", user.username, failures)
        return fail()

    if hasher.needs_rehash(user.password_hash):
        users_repo.set_password_hash(db, user, hasher.hash(password))
    users_repo.record_login_success(db, user, at=now)
    db.commit()
    start_user_session(request.session, user.id)
    logger.info("Login succeeded for %s", user.username)
    return RedirectResponse(next_url, status_code=303)


@router.post("/logout")
def logout(request: Request) -> Response:
    end_user_session(request.session)
    flash(request.session, "You have been logged out.", "info")
    return RedirectResponse(LOGIN_PATH, status_code=303)
