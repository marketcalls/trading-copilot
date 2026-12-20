"""Browser-facing hardening: response headers and a cross-site fetch guard.

Why these exist on a loopback-only app:

- Browsers treat every port on 127.0.0.1 as the same *site*, so a page served
  by another local tool (OpenAlgo on :5000, a dev server) is "same-site" to
  this app. SameSite=Lax cookies are sent along with its requests.
- ``SecurityHeadersMiddleware`` stops such a page from framing the app
  (clickjacking the Delete key button, for example) and locks scripts,
  styles, forms and plugins to this origin.
- ``CrossSiteFetchGuard`` stops such a page from triggering the GET data
  endpoints (which spend broker history quota and write to the cache) with
  plain ``<img>`` or ``<script>`` tags, which no CSRF token protects.
"""

from __future__ import annotations

from typing import Final

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY: Final = (
    "frame-ancestors 'none'; default-src 'self'; script-src 'self'; style-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'"
)

SECURITY_HEADERS: Final[dict[str, str]] = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}

# GET endpoints that may call OpenAlgo. Everything else that changes state is
# a POST and goes through CSRFMiddleware instead.
DATA_PATH_PREFIXES: Final[tuple[str, ...]] = ("/api/", "/data-check/result")

# Sec-Fetch-Site values a legitimate request can carry: our own pages
# (same-origin) and the user typing the URL or opening a bookmark (none).
ALLOWED_FETCH_SITES: Final[frozenset[str]] = frozenset({"same-origin", "none"})


class SecurityHeadersMiddleware:
    """Adds anti-framing, CSP and related headers to every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_wrapper)


class CrossSiteFetchGuard:
    """Refuses data GETs that a browser marks as coming from another site.

    Modern browsers send ``Sec-Fetch-Site`` on every request. A subresource
    load from another local port says "same-site" and one from the internet
    says "cross-site"; both are refused. Clients that send no such header
    (curl, scripts, the test client) are not browsers and cannot carry a
    victim's cookies, so they pass and still need a session as usual.
    """

    def __init__(self, app: ASGIApp, *, prefixes: tuple[str, ...] = DATA_PATH_PREFIXES) -> None:
        self.app = app
        self.prefixes = prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.prefixes):
            await self.app(scope, receive, send)
            return
        site = _header(scope, b"sec-fetch-site")
        if site is not None and site.lower() not in ALLOWED_FETCH_SITES:
            response = JSONResponse(
                {"detail": "Cross-site request refused", "error_type": "cross_site"},
                status_code=403,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return None
