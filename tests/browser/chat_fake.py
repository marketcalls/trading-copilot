"""The fake Responses server for the Phase 5 chat end-to-end test, with slow streams.

tests/fakes/fake_responses.py answers every request with the whole SSE body
at once (it sends a Content-Length). A user can only press Stop while an
answer is still arriving, so this subclass adds one thing: a reply wrapped in
:class:`Slow` is written event by event with a pause in between, on a
connection that closes at the end (HTTP/1.0, no Content-Length). Everything
else, including the request log and the bearer checks, is the shared fake.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.fakes.fake_responses import FakeResponses, Reply, _sse, stream_events

# Private header the handler reads and strips: seconds between SSE events.
_DELAY_HEADER = "x-fake-event-delay"


@dataclass
class Slow:
    """A reply streamed slowly: ``delay`` seconds between SSE events."""

    reply: Reply
    delay: float = 0.25


class ChatFake(FakeResponses):
    """FakeResponses that can stream a reply slowly (for Stop)."""

    def _responses(self, body: Any) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            head = self._script[0] if self._script else None
            if isinstance(head, Slow):
                self._script.popleft()
        if isinstance(head, Slow) and isinstance(body, dict) and body.get("stream") is True:
            data = _sse(stream_events(str(body.get("model")), head.reply))
            headers = {"content-type": "text/event-stream", _DELAY_HEADER: str(head.delay)}
            return 200, headers, data
        return super()._responses(body)

    @contextmanager
    def serve(self) -> Iterator[str]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return None

            def _dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, headers, data = fake.handle(
                    self.command, self.path, dict(self.headers.items()), raw
                )
                delay = float(headers.pop(_DELAY_HEADER, "0") or 0)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if delay <= 0:
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                # No length: the body ends when the connection closes.
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for event in data.split(b"\n\n"):
                        if not event.strip():
                            continue
                        self.wfile.write(event + b"\n\n")
                        self.wfile.flush()
                        time.sleep(delay)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    # The app stopped reading: the user pressed Stop.
                    return

            do_GET = _dispatch  # noqa: N815 (BaseHTTPRequestHandler naming)
            do_POST = _dispatch  # noqa: N815

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/v1"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
