"""Login and logout: GET/POST /login, POST /logout.

Throttling policy: after ``MAX_FAILED_LOGINS`` consecutive failures the
account is locked for ``LOCKOUT_MINUTES``. While locked, no password is
checked at all (so the lock is not a guessing oracle). When a lock runs out
the counter starts again at 0, so a stranger cannot keep the account locked
for good with one wrong attempt per period, and the owner can always run
``uv run python scripts/unlock_admin.py`` to clear a lock by hand. The state
lives on the user row, so restarting the app does not reset it.

Concurrency: sync routes run in a thread pool, so attempts are serialised
behind a process-wide lock and the failure counter is incremented in one
atomic UPDATE ... RETURNING. Parallel guesses therefore count one by one and
at most ``MAX_FAILED_LOGINS`` passwords are verified per lock window.

Messages never say whether the username or the password was wrong.
"""

from __future__ import annotations

import logging
import math
import threading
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

# One login check at a time. This is a single-user app, so serialising costs
# nothing for the owner but stops a burst of parallel guesses from all passing
# the lock check before any of them is counted.
_LOGIN_LOCK = threading.Lock()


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

    with _LOGIN_LOCK:
        # Re-read inside the lock: another attempt may have just counted.
        db.refresh(user)
        now = utcnow()
        if user.locked_until is not None and user.locked_until > now:
            logger.warning("Login rejected for %s: account locked", user.username)
            return fail(_locked_message(user.locked_until, now), status_code=429)
        if user.locked_until is not None:
            users_repo.clear_expired_lock(db, user.id, now)
            db.commit()
            db.refresh(user)

        if not hasher.verify(user.password_hash, password):
            failures, locked_until = users_repo.record_login_failure(
                db,
                user.id,
                max_failures=MAX_FAILED_LOGINS,
                lock_until=now + timedelta(minutes=LOCKOUT_MINUTES),
            )
            db.commit()
            if locked_until is not None and locked_until > now:
                logger.warning(
                    "Account %s locked after %d failed logins", user.username, failures
                )
                return fail(_locked_message(locked_until, now), status_code=429)
            logger.info("Login failed for %s (%d consecutive)", user.username, failures)
            return fail()

        if hasher.needs_rehash(user.password_hash):
            users_repo.set_password_hash(db, user, hasher.hash(password))
        users_repo.record_login_success(db, user, at=now)
        db.commit()
    start_user_session(request.session, user.id, user.session_epoch)
    logger.info("Login succeeded for %s", user.username)
    return RedirectResponse(next_url, status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
) -> Response:
    if user is not None:
        # Revoke every cookie issued so far, not just this browser's copy.
        users_repo.bump_session_epoch(db, user.id)
        db.commit()
    end_user_session(request.session)
    flash(request.session, "You have been logged out.", "info")
    return RedirectResponse(LOGIN_PATH, status_code=303)
