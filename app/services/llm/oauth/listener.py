"""The loopback listener that receives the authorization callback.

A plain thread owns a real socket on ``127.0.0.1`` (port 1455, or an
ephemeral port when that one is taken) for at most 15 minutes and accepts
exactly one valid callback. The request is read and parsed by hand rather
than by ``http.server`` so every rule below is explicit and tested:

* GET only;
* exactly one ``Host`` header, equal to ``127.0.0.1:<port>``;
* the path ``/auth/callback``;
* every query parameter single-valued;
* ``state`` equal to this sign-in's, compared with :func:`hmac.compare_digest`;
* one use: after the first valid callback every request is refused.

A failed ``accept()`` for one connection (a client that reset before it was
accepted, a short resource shortage) is ordinary, above all on Windows, and
never ends the sign-in; only a listening socket that is no longer valid does,
and that is reported as a listener failure, not as an expiry.

Rule order follows OpenAlgo's services/agent/chatgpt_oauth.py (AGPL-3.0).
"""

from __future__ import annotations

import errno
import hmac
import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape
from urllib.parse import parse_qsl, urlsplit

from app.services.llm.oauth import errors
from app.services.llm.oauth.constants import (
    CALLBACK_HOST,
    CALLBACK_PATH,
    CALLBACK_PORT,
    LOGIN_LIFETIME_SECONDS,
)

logger = logging.getLogger(__name__)

ACCEPT_SLICE_SECONDS = 0.25
READ_SECONDS = 5.0
MAX_HEAD_BYTES = 8192
MAX_FIELDS = 32
JOIN_SECONDS = 3.0
RETRY_ACCEPT_SECONDS = 0.05

# accept() errors that concern one connection, or a short shortage; the loop
# goes on. Windows reports Winsock codes (WSAECONNRESET 10054 and so on) as
# errno on socket errors, so both spellings are listed.
_TRANSIENT_ACCEPT_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "EINTR", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENFILE", None),
        getattr(errno, "ENOBUFS", None),
        getattr(errno, "ENOMEM", None),
        getattr(errno, "EPROTO", None),
        10004,  # WSAEINTR
        10024,  # WSAEMFILE
        10035,  # WSAEWOULDBLOCK
        10053,  # WSAECONNABORTED
        10054,  # WSAECONNRESET
        10055,  # WSAENOBUFS
    )
    if code is not None
)


def accept_error_is_transient(exc: OSError) -> bool:
    """True when an ``accept()`` failure concerns one connection, not the socket."""
    if isinstance(exc, ConnectionError | InterruptedError | BlockingIOError):
        return True
    codes = {exc.errno, getattr(exc, "winerror", None)}
    return bool(codes & _TRANSIENT_ACCEPT_ERRNOS)


_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed"}


@dataclass(frozen=True, slots=True)
class Verdict:
    """How to answer one request; ``params`` only for the valid callback."""

    status: int
    page: str
    params: dict[str, str] | None = field(default=None, repr=False)


def parse_head(head: bytes) -> tuple[str, str, list[tuple[str, str]]] | None:
    """``(method, target, headers)`` of an HTTP/1.x request head, or None."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        return None
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        return None
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip():
            return None
        headers.append((name.lower(), value.strip()))
    return parts[0], parts[1], headers


def judge(head: bytes | None, *, port: int, state: str) -> Verdict:
    """Apply the callback rules to one request head (pure; one-use is the caller's)."""
    request = parse_head(head) if head is not None else None
    if request is None:
        return Verdict(400, errors.PAGE_INVALID)
    method, target, headers = request
    if method != "GET":
        return Verdict(405, errors.PAGE_INVALID)
    hosts = [value for name, value in headers if name == "host"]
    if len(hosts) != 1 or hosts[0].lower() != f"{CALLBACK_HOST}:{port}":
        return Verdict(400, errors.PAGE_INVALID)
    # "//host/path" would parse as a network path; only an origin-form target is valid.
    if not target.startswith("/") or target.startswith("//"):
        return Verdict(404, errors.PAGE_INVALID)
    parts = urlsplit(target)
    if parts.path != CALLBACK_PATH or parts.fragment:
        return Verdict(404, errors.PAGE_INVALID)
    try:
        pairs = parse_qsl(
            parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=MAX_FIELDS
        )
    except ValueError:
        return Verdict(400, errors.PAGE_INVALID)
    names = [name for name, _value in pairs]
    params = dict(pairs)
    given = params.get("state", "")
    if (
        not pairs
        or len(names) != len(set(names))
        or not hmac.compare_digest(given.encode("utf-8"), state.encode("utf-8"))
    ):
        return Verdict(400, errors.PAGE_INVALID)
    page = errors.PAGE_DENIED if "error" in params else errors.PAGE_FINISHING
    return Verdict(200, page, params)


def render_reply(status: int, text: str) -> bytes:
    """A tiny self-contained page; nothing on it can load or run anything."""
    page = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        "<title>Trading Copilot</title></head><body><p>"
        f"{escape(text)}</p></body></html>"
    ).encode()
    head = (
        f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(page)}\r\n"
        "Cache-Control: no-store\r\n"
        "Referrer-Policy: no-referrer\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    return head + page


def bind(preferred_port: int = CALLBACK_PORT) -> socket.socket:
    """A listening socket on 127.0.0.1, on ``preferred_port`` or else an ephemeral port.

    Raises:
        OAuthError: When no port could be bound.
    """
    for port in dict.fromkeys((preferred_port, 0)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # On Windows SO_REUSEADDR would let another program bind the same
            # port and steal the callback; SO_EXCLUSIVEADDRUSE prevents that.
            # On POSIX SO_REUSEADDR only skips TIME_WAIT.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((CALLBACK_HOST, port))
            sock.listen(4)
            sock.settimeout(ACCEPT_SLICE_SECONDS)
            return sock
        except OSError:
            sock.close()
    raise errors.OAuthError(errors.LISTENER_FAILED)


def _read_head(conn: socket.socket) -> bytes | None:
    data = b""
    deadline = time.monotonic() + READ_SECONDS
    while b"\r\n\r\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or len(data) > MAX_HEAD_BYTES:
            return None
        conn.settimeout(remaining)
        chunk = conn.recv(2048)
        if not chunk:
            return None
        data += chunk
    head = data.split(b"\r\n\r\n", 1)[0]
    return head if len(head) <= MAX_HEAD_BYTES else None


class CallbackListener:
    """Waits for one valid callback, then hands its parameters to ``on_callback``.

    ``on_callback``, ``on_expire`` and ``on_failure`` run on the listener
    thread, after the socket is closed. Neither ``on_expire`` nor
    ``on_failure`` is called after :meth:`cancel`. ``on_failure`` (the
    listening socket broke) falls back to ``on_expire`` when not given.
    """

    def __init__(
        self,
        *,
        state: str,
        on_callback: Callable[[dict[str, str]], None],
        on_expire: Callable[[], None],
        on_failure: Callable[[], None] | None = None,
        preferred_port: int = CALLBACK_PORT,
        lifetime: float = LOGIN_LIFETIME_SECONDS,
    ) -> None:
        self._state = state
        self._on_callback = on_callback
        self._on_expire = on_expire
        self._on_failure = on_failure
        self._preferred_port = preferred_port
        self._lifetime = lifetime
        self._cancel = threading.Event()
        self._consumed = False
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._deadline = 0.0
        self.port = 0

    def __repr__(self) -> str:
        return f"<CallbackListener port={self.port}>"

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def start(self) -> int:
        """Bind and start the thread; returns the port.

        Raises:
            OAuthError: When no port could be bound.
        """
        self._sock = bind(self._preferred_port)
        self.port = self._sock.getsockname()[1]
        self._deadline = time.monotonic() + self._lifetime
        self._thread = threading.Thread(target=self._serve, name="chatgpt-sign-in", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._sock.close()
            raise errors.OAuthError(errors.START_FAILED) from None
        return self.port

    def cancel(self, *, wait: bool = True) -> None:
        self._cancel.set()
        thread = self._thread
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(JOIN_SECONDS)

    def _serve(self) -> None:
        params: dict[str, str] | None = None
        failed = False
        try:
            params = self._accept_loop()
        except OSError as exc:
            failed = True
            logger.error("The ChatGPT sign-in listener failed: %s", type(exc).__name__)
        finally:
            if self._sock is not None:
                self._sock.close()
        try:
            if params is not None:
                self._on_callback(params)
            elif self._cancel.is_set():
                pass
            elif failed and self._on_failure is not None:
                self._on_failure()
            else:
                self._on_expire()
        except Exception:
            # The thread boundary: anything unexpected is logged, never raised
            # into a thread nobody joins.
            logger.exception("The ChatGPT sign-in could not finish")

    def _accept_loop(self) -> dict[str, str] | None:
        sock = self._sock
        if sock is None:
            return None
        while not self._cancel.is_set():
            if time.monotonic() >= self._deadline:
                return None
            try:
                conn, _peer = sock.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if not accept_error_is_transient(exc):
                    raise
                # One connection failed (a client that reset first) or a
                # short shortage: keep listening for the real callback.
                logger.debug("A connection to the sign-in listener failed: %s", type(exc).__name__)
                time.sleep(RETRY_ACCEPT_SECONDS)
                continue
            try:
                params = self._handle(conn)
            finally:
                conn.close()
            if params is not None:
                return params
        return None

    def _handle(self, conn: socket.socket) -> dict[str, str] | None:
        try:
            head = _read_head(conn)
        except OSError:
            return None
        verdict = judge(head, port=self.port, state=self._state)
        if verdict.params is not None:
            with self._lock:
                accepted = not self._consumed and not self._cancel.is_set()
                if accepted:
                    self._consumed = True
            if not accepted:
                verdict = Verdict(400, errors.PAGE_INVALID)
        try:
            conn.sendall(render_reply(verdict.status, verdict.page))
        except OSError:
            logger.debug("The browser left before the sign-in page was sent")
        return verdict.params
