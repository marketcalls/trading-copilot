"""App-wide access guard: first-run setup redirect and login requirement.

Route dependencies (``get_current_user``) already protect each handler. This
middleware is the second, global layer, so a route that forgets the
dependency is still not reachable anonymously (default deny):

- while the ``users`` table is empty, every path except the setup-exempt ones
  is sent to /setup;
- once an admin exists, every path except the auth-exempt ones needs a
  session carrying a user id. Whether that user still exists is checked by
  the route dependency, which has a DB session at hand.

Exemptions are either fixed paths (/setup, /login, /healthz, /static/) or
declared by the route itself through the dependencies already documented for
those pages:

- ``require_setup_pending`` marks the setup flow: reachable before setup and
  logged out (the dependency itself turns it into a 404 afterwards);
- ``require_setup_done`` without ``get_current_user`` marks a pre-login page
  such as /login: reachable logged out, but only after setup.

The middleware must run inside SessionMiddleware (it reads
``scope["session"]``) and outside CSRFMiddleware, so an expired session on a
stale tab gets a redirect to /login instead of a bare "CSRF check failed".
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import quote

import anyio.to_thread
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.deps import (
    LOGIN_PATH,
    SETUP_PATH,
    get_current_user,
    redirect_response,
    require_setup_done,
    require_setup_pending,
)
from app.core.sessions import session_user_id
from app.db.repositories import users as users_repo

logger = logging.getLogger(__name__)

# Reachable before the admin exists. /healthz must stay public for probes.
SETUP_EXEMPT_PATHS: frozenset[str] = frozenset({SETUP_PATH, "/healthz", "/favicon.ico"})
# Reachable without a login once the admin exists.
AUTH_EXEMPT_PATHS: frozenset[str] = SETUP_EXEMPT_PATHS | {LOGIN_PATH}
PUBLIC_PREFIXES: tuple[str, ...] = ("/static/",)


def login_url_for(request: Request) -> str:
    """The /login URL, remembering a local GET page as ``next``."""
    path = request.url.path
    if request.method != "GET" or path.startswith("/api/") or path == "/":
        return LOGIN_PATH
    if request.url.query:
        path += "?" + request.url.query
    if not path.startswith("/") or path.startswith(("//", "/\\")):
        return LOGIN_PATH
    return f"{LOGIN_PATH}?next={quote(path, safe='/')}"


def _walk(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    for dep in dependant.dependencies:
        if dep.call is not None:
            yield dep.call
        yield from _walk(dep)


class _Exemption:
    """Which gates a route opts out of."""

    __slots__ = ("auth", "setup")

    def __init__(self, *, setup: bool, auth: bool) -> None:
        self.setup = setup
        self.auth = auth


_NONE = _Exemption(setup=False, auth=False)


def _route_exemption(route: APIRoute) -> _Exemption:
    calls = set(_walk(route.dependant))
    if require_setup_pending in calls:
        return _Exemption(setup=True, auth=True)
    if require_setup_done in calls and get_current_user not in calls:
        return _Exemption(setup=False, auth=True)
    return _NONE


def _match_route(routes: Iterable[BaseRoute], scope: Scope) -> tuple[bool, APIRoute | None]:
    """Find the APIRoute that will serve ``scope``.

    Returns (matched, route). ``matched`` is False when nothing matches.
    ``route`` is None for a match that is not a plain APIRoute (a mount, or a
    route nested in a way this walker does not resolve); the caller then
    applies both gates, so an unresolved route fails closed.

    Uses only ``BaseRoute.matches``. FastAPI wraps included routers in an
    internal route type; its ``original_router`` is followed when present.
    Child routes are matched on their own path, so a router included with a
    prefix does not resolve and simply gets the default (guarded) treatment.
    """
    partial: tuple[bool, APIRoute | None] | None = None
    for route in routes:
        match, _ = route.matches(scope)
        if match is Match.NONE:
            continue
        if isinstance(route, APIRoute):
            result: tuple[bool, APIRoute | None] = (True, route)
        else:
            child = getattr(route, "original_router", None)
            child_routes = getattr(child, "routes", None)
            if child_routes is not None:
                _, nested = _match_route(child_routes, scope)
                result = (True, nested)
            else:
                result = (True, None)
        if match is Match.FULL:
            return result
        if partial is None:
            partial = result
    return partial or (False, None)


class GuardMiddleware:
    """Pure ASGI middleware enforcing setup-then-login for every route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Keyed by route object identity; routes live as long as the app.
        self._cache: dict[int, _Exemption] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        if path.startswith(PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return

        exemption = self._exemption(scope)
        if exemption is None or path in SETUP_EXEMPT_PATHS or exemption.setup:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if not await self._setup_complete(scope):
            response = redirect_response(request, SETUP_PATH, unauthenticated=True)
            await response(scope, receive, send)
            return

        auth_exempt = path in AUTH_EXEMPT_PATHS or exemption.auth
        session: dict[str, Any] = scope.get("session", {})
        if not auth_exempt and session_user_id(session) is None:
            response = redirect_response(request, login_url_for(request), unauthenticated=True)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _exemption(self, scope: Scope) -> _Exemption | None:
        """Exemption declared by the route that will handle this request.

        Returns None when no route matches at all: the router answers 404
        then, which reveals nothing, so there is nothing to guard.
        """
        router = getattr(scope.get("app"), "router", None)
        # A shallow copy: matching may stash routing state in the scope.
        matched, route = _match_route(getattr(router, "routes", ()), dict(scope))
        if not matched:
            return None
        if route is None:
            return _NONE
        key = id(route)
        cached = self._cache.get(key)
        if cached is None:
            cached = self._cache[key] = _route_exemption(route)
        return cached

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
            # The lifespan has not run; fail closed.
            return False

        def check() -> bool:
            with factory() as db:
                return users_repo.any_exist(db)

        # SQLite access is blocking; keep it off the event loop.
        done = await anyio.to_thread.run_sync(check)
        if done:
            state.setup_complete = True
        return done
