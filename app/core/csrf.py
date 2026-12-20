"""Per-session CSRF protection for every unsafe HTTP method.

The token lives in the signed session cookie and must be echoed by the client
either in the ``X-CSRF-Token`` header (HTMX and fetch, wired up by
static/js/app.js) or in a ``csrf_token`` form field (plain HTML forms).

SameSite=Lax already blocks most cross-site POSTs; the token is the second,
explicit layer and also covers same-site attackers such as other local apps
on 127.0.0.1 with a different port.
"""

from __future__ import annotations

import hmac
import secrets
from typing import Any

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


class CSRFMiddleware:
    """Rejects unsafe requests without a valid token. Must run inside SessionMiddleware."""

    def __init__(self, app: ASGIApp, *, exempt_paths: frozenset[str] = frozenset()) -> None:
        self.app = app
        self.exempt_paths = exempt_paths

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
