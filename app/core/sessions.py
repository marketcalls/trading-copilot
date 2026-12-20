"""Signed cookie sessions with an idle timeout and an absolute lifetime.

The session is a small dict serialized into a signed (not encrypted) cookie by
itsdangerous. It must therefore never hold secrets: only the user id, the
user's session epoch, the issue time and the CSRF token. The signing key is an HKDF sub-key of the app
master key, separate from the key that seals stored secrets.

The cookie is re-signed on every response, which refreshes its timestamp. The
signature max-age is the idle timeout, so a session that sees no request for
``idle_seconds`` stops validating. ``iat`` enforces the absolute lifetime.

Revocation: a signed cookie cannot be deleted from a copy someone else holds,
so each session also carries ``ep``, the user's ``session_epoch`` at login.
Logout increments the epoch in the database and the route dependency
rejects any cookie whose epoch is stale (app/api/deps.py).
"""

from __future__ import annotations

import time
from http.cookies import SimpleCookie
from typing import Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SESSION_COOKIE = "copilot_session"
SESSION_SALT = "trading-copilot.session.v1"

KEY_USER_ID = "uid"
KEY_EPOCH = "ep"
KEY_ISSUED_AT = "iat"
KEY_CSRF = "csrf"
KEY_FLASH = "_flash"


class SessionSerializer:
    """Wraps itsdangerous with the copilot salt and lifetime rules."""

    def __init__(self, key: bytes, idle_seconds: int, max_age_seconds: int) -> None:
        self._serializer = URLSafeTimedSerializer(key, salt=SESSION_SALT)
        self.idle_seconds = idle_seconds
        self.max_age_seconds = max_age_seconds

    def dumps(self, data: dict[str, Any]) -> str:
        return str(self._serializer.dumps(data))

    def loads(self, cookie_value: str) -> dict[str, Any]:
        """Return the session dict, or an empty dict if invalid or expired."""
        try:
            data = self._serializer.loads(cookie_value, max_age=self.idle_seconds)
        except BadSignature:  # also covers SignatureExpired
            return {}
        if not isinstance(data, dict):
            return {}
        issued_at = data.get(KEY_ISSUED_AT)
        if isinstance(issued_at, int | float) and time.time() - issued_at > self.max_age_seconds:
            return {}
        return data


class SessionMiddleware:
    """Pure ASGI middleware exposing ``request.session`` (scope["session"])."""

    def __init__(
        self,
        app: ASGIApp,
        serializer: SessionSerializer,
        *,
        cookie_name: str = SESSION_COOKIE,
        secure: bool = False,
    ) -> None:
        self.app = app
        self.serializer = serializer
        self.cookie_name = cookie_name
        self.secure = secure

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        raw = connection.cookies.get(self.cookie_name)
        had_cookie = raw is not None
        scope["session"] = self.serializer.loads(raw) if raw else {}
        # Static assets do not need a refreshed cookie, and skipping them
        # keeps the browser from rewriting it dozens of times per page.
        refresh = not scope.get("path", "").startswith("/static/")

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start" and refresh:
                headers = MutableHeaders(scope=message)
                session: dict[str, Any] = scope["session"]
                if session:
                    headers.append("Set-Cookie", self._cookie(self.serializer.dumps(session)))
                elif had_cookie:
                    headers.append("Set-Cookie", self._cookie("", expire=True))
            await send(message)

        await self.app(scope, receive, send_wrapper)

    def _cookie(self, value: str, *, expire: bool = False) -> str:
        cookie: SimpleCookie = SimpleCookie()
        cookie[self.cookie_name] = value
        morsel = cookie[self.cookie_name]
        morsel["path"] = "/"
        morsel["httponly"] = True
        morsel["samesite"] = "Lax"
        if self.secure:
            morsel["secure"] = True
        if expire:
            morsel["max-age"] = 0
            morsel["expires"] = "Thu, 01 Jan 1970 00:00:00 GMT"
        else:
            # Browser-side expiry mirrors the idle timeout; the server-side
            # signature check is the real enforcement.
            morsel["max-age"] = self.serializer.idle_seconds
        return morsel.OutputString()


def start_user_session(session: dict[str, Any], user_id: int, epoch: int) -> None:
    """Begin a fresh authenticated session.

    Clearing first and issuing a new CSRF token prevents session fixation: any
    state planted before login does not survive it.
    """
    from app.core.csrf import new_csrf_token  # local import avoids a cycle

    session.clear()
    session[KEY_USER_ID] = user_id
    session[KEY_EPOCH] = epoch
    session[KEY_ISSUED_AT] = int(time.time())
    session[KEY_CSRF] = new_csrf_token()


def end_user_session(session: dict[str, Any]) -> None:
    session.clear()


def session_user_id(session: dict[str, Any]) -> int | None:
    value = session.get(KEY_USER_ID)
    return value if isinstance(value, int) else None


def session_epoch(session: dict[str, Any]) -> int | None:
    value = session.get(KEY_EPOCH)
    return value if isinstance(value, int) else None
