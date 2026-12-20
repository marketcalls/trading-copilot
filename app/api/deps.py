"""FastAPI dependencies shared by every route module.

Typical use in a route:

    @router.get("/settings")
    def settings_page(
        request: Request,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
        prefs: SettingsService = Depends(get_settings_service),
    ) -> HTMLResponse: ...

``get_current_user`` handles both gates: with no admin yet it redirects to
/setup, without a valid session it redirects to /login. HTMX requests get an
``HX-Redirect`` header instead of a 303 so the whole page navigates, and
/api/ requests get a JSON 401.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import JSONResponse, RedirectResponse, Response

from app.config import Settings
from app.core.security import PasswordHasher
from app.core.sessions import end_user_session, session_epoch, session_user_id
from app.db.models import User
from app.db.repositories import users as users_repo
from app.services.secrets_service import SecretsService
from app.services.settings_service import SettingsService

SETUP_PATH = "/setup"
LOGIN_PATH = "/login"


class RedirectRequired(Exception):  # noqa: N818  (control flow, not an error)
    """Raised by dependencies to send the client elsewhere."""

    def __init__(self, url: str, *, unauthenticated: bool = False) -> None:
        super().__init__(url)
        self.url = url
        self.unauthenticated = unauthenticated


def redirect_response(request: Request, url: str, *, unauthenticated: bool = False) -> Response:
    """The right redirect for the kind of request."""
    if unauthenticated and request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    if request.headers.get("hx-request") == "true":
        # A 303 inside an HTMX swap would render the login page into a
        # fragment; HX-Redirect makes the browser navigate instead.
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


async def redirect_required_handler(request: Request, exc: Exception) -> Response:
    if not isinstance(exc, RedirectRequired):
        raise exc
    return redirect_response(request, exc.url, unauthenticated=exc.unauthenticated)


# App-scoped objects created in the lifespan.


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


def get_settings_service(request: Request) -> SettingsService:
    return request.app.state.settings_service  # type: ignore[no-any-return]


def get_secrets_service(request: Request) -> SecretsService:
    return request.app.state.secrets_service  # type: ignore[no-any-return]


def get_password_hasher(request: Request) -> PasswordHasher:
    return request.app.state.password_hasher  # type: ignore[no-any-return]


def get_db(request: Request) -> Iterator[Session]:
    """One Session per request, rolled back on error and always closed."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    db = factory()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# Gates.


def setup_done(db: Session) -> bool:
    return users_repo.any_exist(db)


def require_setup_done(db: Session = Depends(get_db)) -> None:
    """For pages that only make sense after setup, such as /login."""
    if not setup_done(db):
        raise RedirectRequired(SETUP_PATH)


def require_setup_pending(db: Session = Depends(get_db)) -> None:
    """For /setup: it disappears (404) once an admin exists."""
    if setup_done(db):
        raise HTTPException(status_code=404)


def get_optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    user_id = session_user_id(request.session)
    if user_id is None:
        return None
    user = users_repo.get(db, user_id)
    if user is None or session_epoch(request.session) != user.session_epoch:
        # The user row is gone (for example after a DB reset), or the cookie
        # predates a logout (its epoch is stale): drop the session so a
        # copied cookie stops working.
        end_user_session(request.session)
        return None
    request.state.user = user
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_optional_user(request, db)
    if user is not None:
        return user
    if not setup_done(db):
        raise RedirectRequired(SETUP_PATH, unauthenticated=True)
    raise RedirectRequired(login_url_for(request), unauthenticated=True)


def login_url_for(request: Request) -> str:
    """The /login URL, remembering a local GET page as ``next``.

    Only local paths are kept, so this cannot become an open redirect.
    """
    path = request.url.path
    if request.method != "GET" or path.startswith("/api/") or path == "/":
        return LOGIN_PATH
    if request.url.query:
        path += "?" + request.url.query
    if safe_next_url(path, default="") != path:
        return LOGIN_PATH
    return f"{LOGIN_PATH}?next={quote(path, safe='/')}"


def safe_next_url(value: Any, default: str = "/") -> str:
    """Validate a ``next`` parameter: local absolute paths only."""
    if isinstance(value, str) and value.startswith("/") and not value.startswith(("//", "/\\")):
        return value
    return default
