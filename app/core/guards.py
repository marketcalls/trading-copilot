"""App-wide access guard: first-run setup redirect and login requirement.

Route dependencies (``get_current_user``) already protect each handler. This
middleware is the second, global layer, so a route that forgets the
dependency is still not reachable anonymously:

- while the ``users`` table is empty, every path except the public ones is
  sent to /setup;
- once an admin exists, every path except the public ones (now also /login)
  needs a session with a user id. Whether that user still exists is checked
  by the route dependency, which has a DB session at hand.

It must run inside SessionMiddleware (it reads ``scope["session"]``) and
before CSRFMiddleware, so an expired session on a stale tab gets a redirect
to /login instead of a bare "CSRF check failed".
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import anyio.to_thread
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.sessions import session_user_id
from app.db.repositories import users as users_repo

logger = logging.getLogger(__name__)

SETUP_PATH = "/setup"
LOGIN_PATH = "/login"

# Reachable before the admin exists. /healthz must stay public for probes.
SETUP_EXEMPT_PATHS: frozenset[str] = frozenset({SETUP_PATH, "/healthz", "/favicon.ico"})
# Reachable without a login once the admin exists.
AUTH_EXEMPT_PATHS: frozenset[str] = SETUP_EXEMPT_PATHS | {LOGIN_PATH}
PUBLIC_PREFIXES: tuple[str, ...] = ("/static/",)


def is_setup_exempt(path: str) -> bool:
    return path in SETUP_EXEMPT_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_auth_exempt(path: str) -> bool:
    return path in AUTH_EXEMPT_PATHS or path.startswith(PUBLIC_PREFIXES)


def login_url_for(request: Request) -> str:
    """The /login URL, remembering a local GET target as ``next``."""
    path = request.url.path
    if request.method != "GET" or path.startswith("/api/") or path == "/":
        return LOGIN_PATH
    if request.url.query:
        path += "?" + request.url.query
    if not path.startswith("/") or path.startswith("//"):
        return LOGIN_PATH
    return f"{LOGIN_PATH}?next={quote(path, safe='/')}"


def guard_response(request: Request, url: str) -> Response:
    """HTMX-aware redirect; /api/ clients get a JSON 401 instead."""
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    if request.headers.get("hx-request") == "true":
        # A 303 inside an HTMX swap would render a full page into a fragment.
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


class GuardMiddleware:
    """Pure ASGI middleware enforcing setup-then-login for every route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        if is_setup_exempt(path):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if not await self._setup_complete(scope):
            await guard_response(request, SETUP_PATH)(scope, receive, send)
            return
        if is_auth_exempt(path):
            await self.app(scope, receive, send)
            return

        session: dict[str, Any] = scope.get("session", {})
        if session_user_id(session) is None:
            await guard_response(request, login_url_for(request))(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _setup_complete(scope: Scope) -> bool:
        """True once an admin exists. Cached on app.state after the first yes.

        Users are never deleted in Phase 1, so a positive answer stays true;
        a negative one is re-checked on every request until setup finishes.
        """
        state = scope["app"].state
        if getattr(state, "setup_complete", False):
            return True
        factory: sessionmaker[Session] | None = getattr(state, "session_factory", None)
        if factory is None:
            # Lifespan not run (should not happen in practice); fail closed.
            return False

        def check() -> bool:
            with factory() as db:
                return users_repo.any_exist(db)

        # SQLite access is blocking; keep it off the event loop.
        done = await anyio.to_thread.run_sync(check)
        if done:
            state.setup_complete = True
        return done
