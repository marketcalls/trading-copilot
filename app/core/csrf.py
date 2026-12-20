"""Per-session CSRF protection for every unsafe HTTP method.

The token lives in the signed session cookie and must be echoed by the client
either in the ``X-CSRF-Token`` header (HTMX and fetch, wired up by
static/js/app.js) or in a ``csrf_token`` form field (plain HTML forms).

SameSite=Lax already blocks most cross-site POSTs; the token is the second,
explicit layer and also covers same-site attackers such as other local apps
on 127.0.0.1 with a different port.

A third layer checks ``Origin`` (or ``Referer`` when Origin is missing): if a
browser says where an unsafe request comes from, it must be this app's own
origin. That holds even if a page somehow obtained a valid token, for
example through DNS rebinding before the Host check existed.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.sessions import KEY_CSRF

CSRF_HEADER = "x-csrf-token"
CSRF_FORM_FIELD = "csrf_token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
FORM_CONTENT_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")
# Upper bound on a body buffered for token extraction. Chart images posted for
# correction in Phase 2 are the largest expected payload.
MAX_BUFFERED_BODY = 25 * 1024 * 1024


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def get_csrf_token(session: dict[str, Any]) -> str:
    """Return the session token, creating one on first use."""
    token = session.get(KEY_CSRF)
    if not isinstance(token, str) or not token:
        token = new_csrf_token()
        session[KEY_CSRF] = token
    return token


def tokens_match(expected: str | None, supplied: str | None) -> bool:
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))


_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_allowed(value: str, allowed_hosts: frozenset[str], port: int) -> bool:
    """True if ``value`` (an Origin or Referer) names this app's own origin."""
    try:
        parts = urlsplit(value.strip())
        hostname = parts.hostname
        actual_port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return False
    if parts.scheme not in _DEFAULT_PORTS or not hostname:
        return False
    host = f"[{hostname}]" if ":" in hostname else hostname.lower()
    return host in allowed_hosts and actual_port == port


class CSRFMiddleware:
    """Rejects unsafe requests without a valid token. Must run inside SessionMiddleware.

    With ``allowed_hosts`` and ``port`` set, unsafe requests whose Origin or
    Referer names any other origin are rejected before the token is looked at.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        exempt_paths: frozenset[str] = frozenset(),
        allowed_hosts: Iterable[str] | None = None,
        port: int | None = None,
    ) -> None:
        self.app = app
        self.exempt_paths = exempt_paths
        self.allowed_hosts = (
            frozenset(h.lower() for h in allowed_hosts) if allowed_hosts is not None else None
        )
        self.port = port

    def _foreign_origin(self, request: Request) -> bool:
        if self.allowed_hosts is None or self.port is None:
            return False
        origin = request.headers.get("origin")
        if origin is not None:
            # "null" (sandboxed frames, some redirects) is never our origin.
            return not origin_allowed(origin, self.allowed_hosts, self.port)
        referer = request.headers.get("referer")
        if referer:
            return not origin_allowed(referer, self.allowed_hosts, self.port)
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        if scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        session: dict[str, Any] = scope.get("session", {})
        expected = session.get(KEY_CSRF)
        request = Request(scope)
        if self._foreign_origin(request):
            await self._reject(scope, receive, send)
            return
        supplied = request.headers.get(CSRF_HEADER)
        if tokens_match(expected, supplied):
            await self.app(scope, receive, send)
            return

        content_type = request.headers.get("content-type", "")
        if not content_type.startswith(FORM_CONTENT_TYPES):
            await self._reject(scope, receive, send)
            return

        # Buffer the body so the form can be parsed here and then replayed,
        # unchanged, to the route handler.
        body = await self._read_body(receive)
        if body is None:
            await PlainTextResponse("Request body too large", status_code=413)(scope, receive, send)
            return
        form = await Request(scope, _replay_receive(body, receive)).form()
        try:
            field = form.get(CSRF_FORM_FIELD)
            supplied = field if isinstance(field, str) else None
        finally:
            await form.close()
        if not tokens_match(expected, supplied):
            await self._reject(scope, receive, send)
            return
        await self.app(scope, _replay_receive(body, receive), send)

    @staticmethod
    async def _read_body(receive: Receive) -> bytes | None:
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_BUFFERED_BODY:
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = PlainTextResponse(
            "CSRF check failed. Reload the page and try again.", status_code=403
        )
        await response(scope, receive, send)


def _replay_receive(body: bytes, upstream: Receive) -> Receive:
    """Yield the buffered body once, then defer to the real channel.

    Deferring (instead of returning a synthetic disconnect) matters for
    streaming responses, which watch ``receive`` to detect a real disconnect.
    """
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await upstream()

    return receive
