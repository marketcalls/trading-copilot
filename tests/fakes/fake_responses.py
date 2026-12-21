"""A local fake of OpenAI's ``POST /v1/responses`` (SSE) and ``GET /v1/models``.

Built to be reused by every phase that tests agents (5 to 9). It never talks to
OpenAI. Two ways to plug it in:

* In memory: ``fake.sync_transport()`` / ``fake.async_transport()`` return
  httpx MockTransports; pass them as the providers' ``sync_inner`` /
  ``async_inner`` so the guarded transport's network side is the fake.
* Over HTTP: ``with fake.serve() as base_url:`` starts a real server on
  127.0.0.1 and returns ``http://127.0.0.1:<port>/v1``. Set
  ``COPILOT_ENV=test`` and ``COPILOT_TEST_OPENAI_API_BASE=<base_url>`` (see
  ``fake.env(base_url)``) to send the app's real transports there.

Scripting: queue replies in the order the model should give them.

    fake.queue(
        tool_call("get_bars", symbol="NIFTY"),     # first request: a tool call
        text("Trend is up", " on the daily."),      # second request: streamed text
    )

A reply may also be a callable ``(request_body) -> Reply`` for answers that
depend on the request (for example the image probe's colour and digit). With
an empty queue the fake answers ``text("ok")``.

Knobs: ``accept_images`` (False answers an ``input_image`` with the plan's 400
``subscription_sharing_unsupported_capability``), ``tokens`` (bearer tokens
accepted; None accepts any non-empty bearer), ``models`` (plan shape) and
``api_models`` (API key shape, served when ``models_shape="api"``),
``models_status`` (an error status for the list), ``api_keys`` (bearers
treated as OpenAI API keys: accepted, and given the API-shaped model list).

Every request is recorded in ``fake.requests`` with method, path, the bearer it
carried and the parsed body, so tests can assert what was sent.
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Container, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

IMAGE_REFUSED_CODE = "subscription_sharing_unsupported_capability"

PLAN_MODELS: list[dict[str, Any]] = [
    {"slug": "plan-alpha", "display_name": "Plan Alpha", "visibility": "list"},
    {"slug": "plan-hidden", "display_name": "Hidden", "visibility": "hide"},
    {"slug": "plan-beta", "display_name": "Plan Beta", "visibility": "list"},
]
API_MODELS: list[dict[str, Any]] = [
    {"id": "gpt-api-one", "object": "model", "created": 1_700_000_000, "owned_by": "x"},
    {"id": "text-embedding-fake", "object": "model", "created": 1_800_000_000, "owned_by": "x"},
    {"id": "gpt-api-two", "object": "model", "created": 1_750_000_000, "owned_by": "x"},
]


@dataclass
class Reply:
    """One scripted model answer: text deltas, function calls, or an error."""

    text_deltas: list[str] = field(default_factory=list)
    function_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    error_status: int | None = None
    error_body: dict[str, Any] | None = None
    # Encrypted reasoning to emit as a reasoning output item before the rest,
    # as a reasoning model does when the request asked for
    # ``include: ["reasoning.encrypted_content"]``.
    reasoning: str | None = None
    usage: dict[str, int] = field(
        default_factory=lambda: {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    )
    # Stream the text message before the function calls (a preamble such as
    # "Let me pull the chart first." that models often write before a tool).
    text_first: bool = False
    # An error event inside an HTTP 200 stream, as the plan reports its usage
    # limit: {"kind": "error" | "response.failed", "code", "message", extra}.
    stream_error: dict[str, Any] | None = None
    # Extra response headers (for example Retry-After).
    headers: dict[str, str] = field(default_factory=dict)


def text(*deltas: str) -> Reply:
    """A streamed assistant message made of these text deltas."""
    return Reply(text_deltas=list(deltas) or [""])


def tool_call(name: str, **arguments: Any) -> Reply:
    """One function call with JSON arguments (streamed in two argument deltas)."""
    return Reply(function_calls=[(name, arguments)])


def with_reasoning(reply: Reply, encrypted: str = "enc_fake_reasoning") -> Reply:
    """``reply`` preceded by a reasoning item carrying ``encrypted_content``."""
    reply.reasoning = encrypted
    return reply


def text_then_tool(preamble: str, name: str, **arguments: Any) -> Reply:
    """A short text, then one function call, in the same response."""
    return Reply(text_deltas=[preamble], function_calls=[(name, arguments)], text_first=True)


def tool_calls(*calls: tuple[str, dict[str, Any]]) -> Reply:
    """Several function calls in one response."""
    return Reply(function_calls=list(calls))


def error(
    status: int,
    code: str,
    message: str = "Refused by the fake.",
    *,
    headers: dict[str, str] | None = None,
) -> Reply:
    return Reply(
        error_status=status,
        error_body={"error": {"message": message, "type": "invalid_request_error", "code": code}},
        headers=dict(headers or {}),
    )


PLAN_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"
PLAN_LIMIT_MESSAGE = (
    "The ChatGPT user has reached their Subscription Sharing usage limit. Ask the user to try "
    "again after their usage limit resets or use an API key instead."
)


def stream_error(
    code: str = PLAN_LIMIT_CODE,
    message: str = PLAN_LIMIT_MESSAGE,
    *,
    kind: str = "error",
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> Reply:
    """An HTTP 200 stream that fails with an ``error`` (or ``response.failed``) event.

    This is how the ChatGPT plan reports its usage limit. ``extra`` fields
    (for example ``resets_in_seconds=3600``) go into the error object.
    """
    return Reply(
        stream_error={"kind": kind, "code": code, "message": message, **extra},
        headers=dict(headers or {}),
    )


def plan_limit(**extra: Any) -> Reply:
    """The plan's usage limit as an in-stream error event (the acceptance run's shape)."""
    return stream_error(**extra)


ReplySource = Reply | Callable[[dict[str, Any]], Reply]


@dataclass
class RecordedRequest:
    method: str
    path: str
    bearer: str | None
    headers: dict[str, str]
    body: Any


def input_images(body: Any) -> list[bytes]:
    """Decoded bytes of every ``input_image`` data URL in a Responses body."""
    found: list[bytes] = []
    items = body.get("input") if isinstance(body, dict) else None
    for item in items if isinstance(items, list) else []:
        content = item.get("content") if isinstance(item, dict) else None
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "input_image":
                url = str(part.get("image_url") or "")
                if url.startswith("data:") and "," in url:
                    found.append(base64.b64decode(url.split(",", 1)[1]))
                else:
                    found.append(b"")
    return found


def _sse(events: list[dict[str, Any]]) -> bytes:
    for number, event in enumerate(events):
        event["sequence_number"] = number
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def stream_events(model: str, reply: Reply) -> list[dict[str, Any]]:
    """The SSE events OpenAI streams for ``reply`` (the subset Agno reads)."""
    response_id = "resp_" + secrets.token_hex(6)
    created = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "model": model,
        "output": [],
        "usage": None,
    }
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": created},
        {"type": "response.in_progress", "response": created},
    ]
    output: list[dict[str, Any]] = []
    if reply.reasoning is not None:
        item = {
            "type": "reasoning",
            "id": "rs_" + secrets.token_hex(4),
            "summary": [],
            "encrypted_content": reply.reasoning,
        }
        events.append({"type": "response.output_item.added", "output_index": 0, "item": item})
        events.append({"type": "response.output_item.done", "output_index": 0, "item": item})
        output.append(item)

    def add_message() -> None:
        index = len(output)
        full = "".join(reply.text_deltas)
        item = {
            "type": "message",
            "id": "msg_" + secrets.token_hex(4),
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": full, "annotations": []}],
        }
        events.append(
            {
                "type": "response.output_item.added",
                "output_index": index,
                "item": {**item, "status": "in_progress", "content": []},
            }
        )
        for delta in reply.text_deltas:
            events.append(
                {
                    "type": "response.output_text.delta",
                    "item_id": item["id"],
                    "output_index": index,
                    "content_index": 0,
                    "delta": delta,
                }
            )
        events.append(
            {
                "type": "response.output_text.done",
                "item_id": item["id"],
                "output_index": index,
                "content_index": 0,
                "text": full,
            }
        )
        events.append({"type": "response.output_item.done", "output_index": index, "item": item})
        output.append(item)

    has_text = bool(reply.text_deltas) and not (reply.function_calls and reply.text_deltas == [""])
    if has_text and reply.text_first:
        add_message()
    for name, arguments in reply.function_calls:
        index = len(output)
        args = json.dumps(arguments)
        item = {
            "type": "function_call",
            "id": "fc_" + secrets.token_hex(4),
            "call_id": "call_" + secrets.token_hex(4),
            "name": name,
            "arguments": args,
            "status": "completed",
        }
        half = len(args) // 2
        events.append(
            {
                "type": "response.output_item.added",
                "output_index": index,
                "item": {**item, "status": "in_progress", "arguments": ""},
            }
        )
        for piece in (args[:half], args[half:]):
            events.append(
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": item["id"],
                    "output_index": index,
                    "delta": piece,
                }
            )
        events.append(
            {
                "type": "response.function_call_arguments.done",
                "item_id": item["id"],
                "output_index": index,
                "arguments": args,
            }
        )
        events.append({"type": "response.output_item.done", "output_index": index, "item": item})
        output.append(item)
    if has_text and not reply.text_first:
        add_message()
    usage = {
        **reply.usage,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }
    done = {**created, "status": "completed", "output": output, "usage": usage}
    events.append({"type": "response.completed", "response": done})
    return events


def error_events(model: str, spec: dict[str, Any]) -> list[dict[str, Any]]:
    """The events of a stream that fails at once: created, then the error."""
    created = {
        "id": "resp_" + secrets.token_hex(6),
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "model": model,
        "output": [],
        "usage": None,
    }
    fields = {k: v for k, v in spec.items() if k != "kind"}
    if spec.get("kind") == "response.failed":
        failed = {**created, "status": "failed", "error": fields}
        last: dict[str, Any] = {"type": "response.failed", "response": failed}
    else:
        # The SDK raises only for a data object with an "error" key, as the
        # plan sends it: {"type": "error", "error": {"code", "message", ...}}.
        last = {"type": "error", "error": {"type": "invalid_request_error", **fields}}
    return [{"type": "response.created", "response": created}, last]


def _json(status: int, body: Any) -> tuple[int, dict[str, str], bytes]:
    return status, {"content-type": "application/json"}, json.dumps(body).encode()


class FakeResponses:
    """The fake server's state and request handling (transport independent)."""

    def __init__(
        self,
        *,
        models: list[dict[str, Any]] | None = None,
        api_models: list[dict[str, Any]] | None = None,
        models_shape: str = "plan",
        accept_images: bool = True,
        tokens: Container[str] | None = None,
        api_keys: Container[str] | None = None,
    ) -> None:
        self.models = list(PLAN_MODELS if models is None else models)
        self.api_models = list(API_MODELS if api_models is None else api_models)
        self.models_shape = models_shape
        self.models_status = 200
        self.accept_images = accept_images
        self.tokens = tokens
        # Bearers that are OpenAI API keys: accepted, and the model list is
        # served in the API shape for them whatever ``models_shape`` says, so
        # one server can play both providers (the end-to-end browser tests).
        self.api_keys = api_keys
        self.requests: list[RecordedRequest] = []
        self._script: deque[ReplySource] = deque()
        self._lock = threading.Lock()

    # Scripting and inspection.

    def queue(self, *replies: ReplySource) -> FakeResponses:
        with self._lock:
            self._script.extend(replies)
        return self

    @property
    def pending(self) -> int:
        return len(self._script)

    def bodies(self, path_suffix: str = "/responses") -> list[Any]:
        return [r.body for r in self.requests if r.path.endswith(path_suffix)]

    # Core handler.

    def handle(
        self, method: str, path: str, headers: dict[str, str], raw: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        lowered = {k.lower(): v for k, v in headers.items()}
        auth = lowered.get("authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else None
        body: Any = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                body = raw.decode("utf-8", "replace")
        with self._lock:
            self.requests.append(RecordedRequest(method, path, bearer, lowered, body))
        route = path.split("?", 1)[0]
        is_api_key = bool(bearer) and self.api_keys is not None and bearer in self.api_keys
        if not bearer or (self.tokens is not None and bearer not in self.tokens and not is_api_key):
            return _json(401, {"error": {"message": "Unauthorized", "code": "invalid_api_key"}})
        if method == "GET" and route.endswith("/v1/models"):
            return self._models("api" if is_api_key else self.models_shape)
        if method == "POST" and route.endswith("/v1/responses"):
            return self._responses(body)
        return _json(404, {"error": {"message": "Not found", "code": "not_found"}})

    def _models(self, shape: str) -> tuple[int, dict[str, str], bytes]:
        if self.models_status != 200:
            return _json(self.models_status, {"error": {"message": "Unavailable"}})
        if shape == "api":
            return _json(200, {"object": "list", "data": self.api_models})
        return _json(200, {"models": self.models})

    def _responses(self, body: Any) -> tuple[int, dict[str, str], bytes]:
        if not isinstance(body, dict):
            return _json(400, {"error": {"message": "Bad JSON", "code": "invalid_json"}})
        if body.get("stream") is not True:
            return _json(400, {"error": {"message": "stream required", "code": "stream_required"}})
        if input_images(body) and not self.accept_images:
            return _json(
                400,
                {
                    "error": {
                        "message": "Images are not supported for this request.",
                        "type": "invalid_request_error",
                        "code": IMAGE_REFUSED_CODE,
                    }
                },
            )
        with self._lock:
            source = self._script.popleft() if self._script else text("ok")
        reply = source(body) if callable(source) else source
        if reply.error_status is not None:
            status, headers, data = _json(reply.error_status, reply.error_body or {})
            return status, {**headers, **reply.headers}, data
        if reply.stream_error is not None:
            data = _sse(error_events(str(body.get("model")), reply.stream_error))
            return 200, {"content-type": "text/event-stream", **reply.headers}, data
        data = _sse(stream_events(str(body.get("model")), reply))
        return 200, {"content-type": "text/event-stream", **reply.headers}, data

    # httpx adapters.

    def _mock_handler(self, request: httpx.Request) -> httpx.Response:
        status, headers, data = self.handle(
            request.method, request.url.raw_path.decode(), dict(request.headers), request.read()
        )
        return httpx.Response(status, headers=headers, content=data)

    def sync_transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._mock_handler)

    def async_transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            raw = await request.aread()
            status, headers, data = self.handle(
                request.method, request.url.raw_path.decode(), dict(request.headers), raw
            )
            return httpx.Response(status, headers=headers, content=data)

        return httpx.MockTransport(handler)

    # Real HTTP server.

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
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _dispatch  # noqa: N815 (BaseHTTPRequestHandler naming)
            do_POST = _dispatch  # noqa: N815

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/v1"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @staticmethod
    def env(base_url: str) -> dict[str, str]:
        """Environment that points the app's model transports at ``base_url``."""
        return {"COPILOT_ENV": "test", "COPILOT_TEST_OPENAI_API_BASE": base_url}


class StaticCredential:
    """A test credential source returning a fixed (fake) bearer, or None."""

    def __init__(self, token: str | None) -> None:
        self.token = token
        self.calls = 0

    def get(self) -> str | None:
        self.calls += 1
        return self.token

    async def aget(self) -> str | None:
        self.calls += 1
        return self.token

    def __deepcopy__(self, memo: dict[int, Any]) -> StaticCredential:
        return self
