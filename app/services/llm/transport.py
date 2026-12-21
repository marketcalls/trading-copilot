"""httpx transports that guard every model request this app sends.

Both providers (ChatGPT plan and OpenAI API key) build Agno's OpenAIResponses
on top of these transports, so the security rules sit at the last step before
bytes leave the process, below the OpenAI SDK and below Agno:

* Only ``POST {base}/responses`` and ``GET {base}/models`` are allowed, on the
  exact scheme, host and port of :func:`endpoints.api_base`. Any other host,
  path, method or a query string is answered locally with a refusal and never
  reaches the network. A redirect is a new request and is checked the same way.
* The bearer is read fresh from the credential source on every request (the
  SDK only ever sees a placeholder key), so a refreshed plan token or a
  replaced API key applies at once and a deleted one stops at once.
* An optional shaper rewrites the JSON body (the plan rules) and may refuse it.

A refusal is returned as a local HTTP error response, not raised: the OpenAI
SDK retries and then hides any transport exception behind "Connection error",
while a 400 or 401 response reaches Agno with our readable message intact and
is never retried (local refusals also carry ``x-should-retry: false``). No
refusal message contains the token.

Credential outcomes, and what the registry makes of them:

* no credential (not signed in, no key): local 401 ``copilot_not_signed_in``,
  an auth failure, so the registry may fall back to the next provider;
* a credential that exists but cannot be used right now (a plan renewal that
  hit a network or issuer outage): local 503 ``copilot_plan_unavailable``,
  not an auth failure, so nothing moves to a provider that may cost money;
* a synchronous call made on the event loop thread: the bridge's
  :class:`SyncOnLoopError` is re-raised, never turned into "not signed in".

Which upstream statuses count as an auth failure is policy: the plan treats
only 401 so (its 403 means "this plan will not run this model"), the API key
401 and 403.

Errors inside a 200 stream: the plan reports its usage limit (and other
refusals) as an ``error`` or ``response.failed`` event on an HTTP 200
``/v1/responses`` stream. Agno keeps only the message text of that event, so
the transport reads the stream's ``data:`` lines as they pass (the bytes are
not changed) and records the error code and any reset time in the tap. A
usage limit also marks the provider's :class:`UsageLimitState`, which a later
completed response clears.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

import httpx

from app.services.llm import endpoints
from app.services.llm.bridge import SyncOnLoopError
from app.services.llm.errors import (
    CredentialUnavailableError,
    PlanRequestError,
    explain_failure,
    safe_message,
)
from app.services.llm.usage_limit import (
    SseErrorScanner,
    StreamError,
    UsageLimitState,
    is_limit_code,
    reset_time,
)

logger = logging.getLogger(__name__)

REFUSED_HEADER: Final = "x-copilot-refused"
CODE_ENDPOINT: Final = "copilot_endpoint_refused"
CODE_NOT_SIGNED_IN: Final = "copilot_not_signed_in"
CODE_REQUEST: Final = "copilot_request_refused"
CODE_UNAVAILABLE: Final = "copilot_plan_unavailable"
DEFAULT_AUTH_STATUSES: Final = frozenset({401, 403})

WRONG_ADDRESS = "Trading Copilot stopped a model request to an unexpected address."
UNREADABLE = "Trading Copilot could not prepare this model request."

# Never forwarded: the SDK's placeholder key, framing headers that httpx
# recomputes for the rewritten body.
_ALWAYS_DROPPED = frozenset({"authorization", "content-length", "host", "transfer-encoding"})

Shaper = Callable[[dict[str, Any]], dict[str, Any]]


class Credential(Protocol):
    """Where a transport gets its bearer. Both methods return None when absent."""

    def get(self) -> str | None: ...

    async def aget(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class TransportPolicy:
    """What differs between providers."""

    label: str
    not_signed_in_message: str
    shaper: Shaper | None = None
    streaming_only: bool = False
    stream_only_message: str = ""
    strip_headers: frozenset[str] = frozenset()
    # Upstream statuses that mean "this credential was refused", the only
    # ones that let the registry move to the next provider.
    auth_statuses: frozenset[int] = DEFAULT_AUTH_STATUSES
    # Read a bare 403 the plan way ("this plan will not run this model").
    plan_errors: bool = False


@dataclass
class ResponseTap:
    """The last error the transport saw, for auth fallback decisions and messages.

    Agno turns a failed streamed run into an error event that keeps only the
    message text, so the registry and the runner read the HTTP status, the
    error code and the reset time from here instead. An error event inside a
    200 stream is recorded too (``last_status`` stays None for it: the HTTP
    request itself succeeded). Shared by reference on copy: an Agno deep copy
    of the model must still report into the same tap.
    """

    last_status: int | None = None
    last_error_code: str | None = None
    last_retry_at: datetime | None = None
    requests: int = 0
    auth_statuses: frozenset[int] = DEFAULT_AUTH_STATUSES
    # The provider's usage-limit state (the plan's), shared by all its taps.
    usage_limit: UsageLimitState | None = None

    def __deepcopy__(self, memo: dict[int, Any]) -> ResponseTap:
        return self

    def reset(self) -> None:
        self.last_status = None
        self.last_error_code = None
        self.last_retry_at = None

    def record(
        self, status: int, code: str | None, retry_at: datetime | None = None
    ) -> None:
        self.requests += 1
        if status >= 400:
            self.last_status = status
            self.last_error_code = code
            self.last_retry_at = retry_at
            self._note_limit(code, retry_at)

    def record_stream_error(self, error: StreamError) -> None:
        """An ``error`` or ``response.failed`` event inside a 200 stream."""
        self.last_error_code = error.code
        self.last_retry_at = error.retry_at
        self._note_limit(error.code, error.retry_at)

    def record_completed(self) -> None:
        """A response completed: the plan is serving again."""
        if self.usage_limit is not None:
            self.usage_limit.clear()

    def _note_limit(self, code: str | None, retry_at: datetime | None) -> None:
        if self.usage_limit is not None and is_limit_code(code):
            self.usage_limit.hit(retry_at)

    @property
    def has_error(self) -> bool:
        """True when a failed status or an in-stream error was recorded."""
        return self.last_status is not None or self.last_error_code is not None

    @property
    def auth_failed(self) -> bool:
        return self.last_status in self.auth_statuses


def refusal(request: httpx.Request, status: int, code: str, message: str) -> httpx.Response:
    body = {"error": {"message": message, "type": "invalid_request_error", "code": code}}
    # x-should-retry: false keeps the SDK from repeating a local refusal (it
    # would otherwise retry a 503 and wait for the credential a second time).
    headers = {REFUSED_HEADER: code, "x-should-retry": "false"}
    return httpx.Response(status, json=body, headers=headers, request=request)


def endpoint_allowed(method: str, url: httpx.URL) -> bool:
    """True only for the two endpoints the provider layer uses."""
    base = httpx.URL(endpoints.api_base())
    if (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port):
        return False
    if url.userinfo or url.query or url.fragment:
        return False
    prefix = base.path.rstrip("/")
    allowed = {
        ("POST", prefix + endpoints.RESPONSES_PATH),
        ("GET", prefix + endpoints.MODELS_PATH),
    }
    return (method.upper(), url.path) in allowed


def _error_body(content: bytes) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """The error code, the ``error`` object and the whole body of an error response."""
    try:
        body = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, {}, {}
    if not isinstance(body, dict):
        return None, {}, {}
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    code = error.get("code")
    return (code if isinstance(code, str) else None), error, body


def _is_event_stream(response: httpx.Response) -> bool:
    kind = response.headers.get("content-type", "")
    return response.status_code < 400 and "text/event-stream" in kind.lower()


def _scanner_for(tap: ResponseTap) -> SseErrorScanner:
    return SseErrorScanner(tap.record_stream_error, tap.record_completed)


class _ScannedStream(httpx.SyncByteStream):
    """A sync response stream passed through an :class:`SseErrorScanner`."""

    def __init__(self, inner: Any, scanner: SseErrorScanner) -> None:
        self._inner = inner
        self._scanner = scanner

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._inner:
            self._scanner.feed(chunk)
            yield chunk
        self._scanner.close()

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if close is not None:
            close()


class _AsyncScannedStream(httpx.AsyncByteStream):
    """An async response stream passed through an :class:`SseErrorScanner`."""

    def __init__(self, inner: Any, scanner: SseErrorScanner) -> None:
        self._inner = inner
        self._scanner = scanner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            self._scanner.feed(chunk)
            yield chunk
        self._scanner.close()

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if close is not None:
            await close()


def _loaded(response: httpx.Response) -> bytes | None:
    """The body when it is already in memory (an in-memory transport), else None."""
    try:
        return response.content
    except httpx.ResponseNotRead:
        return None


def _scan_loaded(tap: ResponseTap, content: bytes) -> None:
    scanner = _scanner_for(tap)
    scanner.feed(content)
    scanner.close()


class _Guard:
    """The checks shared by the sync and async transports."""

    def __init__(self, policy: TransportPolicy, tap: ResponseTap | None) -> None:
        self.policy = policy
        self.tap = tap if tap is not None else ResponseTap()
        self.tap.auth_statuses = policy.auth_statuses

    def inspect(self, request: httpx.Request, body: bytes) -> httpx.Response | bytes | None:
        """A refusal response, the (possibly rewritten) body to send, or None for GET."""
        if not endpoint_allowed(request.method, request.url):
            logger.warning(
                "%s: refused a %s request to an address outside the allow list",
                self.policy.label,
                request.method,
            )
            return refusal(request, 400, CODE_ENDPOINT, WRONG_ADDRESS)
        if request.method.upper() == "GET":
            return None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return refusal(request, 400, CODE_REQUEST, UNREADABLE)
        if not isinstance(parsed, dict):
            return refusal(request, 400, CODE_REQUEST, UNREADABLE)
        if self.policy.streaming_only and parsed.get("stream") is not True:
            return refusal(request, 400, CODE_REQUEST, self.policy.stream_only_message)
        if self.policy.shaper is not None:
            try:
                parsed = self.policy.shaper(parsed)
            except PlanRequestError as exc:
                return refusal(request, 400, CODE_REQUEST, str(exc))
        return json.dumps(parsed, separators=(",", ":")).encode("utf-8")

    def not_signed_in(self, request: httpx.Request) -> httpx.Response:
        return refusal(request, 401, CODE_NOT_SIGNED_IN, self.policy.not_signed_in_message)

    def unavailable(self, request: httpx.Request, message: str) -> httpx.Response:
        return refusal(request, 503, CODE_UNAVAILABLE, safe_message(message))

    def authorize(self, request: httpx.Request, body: bytes | None, token: str) -> httpx.Request:
        dropped = _ALWAYS_DROPPED | self.policy.strip_headers
        headers = [
            (name, value)
            for name, value in request.headers.multi_items()
            if name.lower() not in dropped
        ]
        headers.append(("Authorization", f"Bearer {token}"))
        return httpx.Request(
            request.method,
            request.url,
            headers=headers,
            content=body,
            extensions=request.extensions,
        )


class GuardedTransport(httpx.BaseTransport):
    """Synchronous guarded transport (Agno ``Agent.run`` and the sync SDK client)."""

    def __init__(
        self,
        credential: Credential,
        policy: TransportPolicy,
        *,
        tap: ResponseTap | None = None,
        inner: httpx.BaseTransport | None = None,
    ) -> None:
        self._credential = credential
        self._guard = _Guard(policy, tap)
        self._inner = inner if inner is not None else httpx.HTTPTransport()

    @property
    def tap(self) -> ResponseTap:
        return self._guard.tap

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        verdict = self._guard.inspect(request, request.read())
        if isinstance(verdict, httpx.Response):
            return self._recorded(verdict)
        try:
            token = _safe_token(self._credential.get, self._guard.policy.label)
        except CredentialUnavailableError as exc:
            return self._recorded(self._guard.unavailable(request, str(exc)))
        if not token:
            return self._recorded(self._guard.not_signed_in(request))
        response = self._inner.handle_request(self._guard.authorize(request, verdict, token))
        return self._recorded(response)

    def _recorded(self, response: httpx.Response) -> httpx.Response:
        tap = self._guard.tap
        if response.status_code >= 400:
            code, error, body = _error_body(response.read())
            retry_at = reset_time(headers=response.headers, payloads=(error, body))
            tap.record(response.status_code, code, retry_at)
            return response
        tap.record(response.status_code, None)
        if _is_event_stream(response):
            content = _loaded(response)
            if content is not None:
                _scan_loaded(tap, content)
            else:
                response.stream = _ScannedStream(response.stream, _scanner_for(tap))
        return response

    def close(self) -> None:
        self._inner.close()


class AsyncGuardedTransport(httpx.AsyncBaseTransport):
    """Asynchronous guarded transport (Agno ``Agent.arun``, discovery, probes)."""

    def __init__(
        self,
        credential: Credential,
        policy: TransportPolicy,
        *,
        tap: ResponseTap | None = None,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential = credential
        self._guard = _Guard(policy, tap)
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport()

    @property
    def tap(self) -> ResponseTap:
        return self._guard.tap

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        verdict = self._guard.inspect(request, await request.aread())
        if isinstance(verdict, httpx.Response):
            return await self._recorded(verdict)
        try:
            token = await _safe_atoken(self._credential.aget, self._guard.policy.label)
        except CredentialUnavailableError as exc:
            return await self._recorded(self._guard.unavailable(request, str(exc)))
        if not token:
            return await self._recorded(self._guard.not_signed_in(request))
        prepared = self._guard.authorize(request, verdict, token)
        response = await self._inner.handle_async_request(prepared)
        return await self._recorded(response)

    async def _recorded(self, response: httpx.Response) -> httpx.Response:
        tap = self._guard.tap
        if response.status_code >= 400:
            code, error, body = _error_body(await response.aread())
            retry_at = reset_time(headers=response.headers, payloads=(error, body))
            tap.record(response.status_code, code, retry_at)
            return response
        tap.record(response.status_code, None)
        if _is_event_stream(response):
            content = _loaded(response)
            if content is not None:
                _scan_loaded(tap, content)
            else:
                response.stream = _AsyncScannedStream(response.stream, _scanner_for(tap))
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def _safe_token(getter: Callable[[], str | None], label: str) -> str | None:
    """The token, or None when there is none.

    Raises:
        CredentialUnavailableError: The credential exists but is unusable for now.
        SyncOnLoopError: A synchronous call was made on the event loop thread.
    """
    try:
        token = getter()
    except (CredentialUnavailableError, SyncOnLoopError):
        raise
    except Exception as exc:
        # The type name only: an exception message could quote a token.
        logger.warning("%s: the credential could not be read (%s)", label, type(exc).__name__)
        return None
    return token if isinstance(token, str) and token else None


async def _safe_atoken(getter: Callable[[], Any], label: str) -> str | None:
    try:
        token = await getter()
    except (CredentialUnavailableError, SyncOnLoopError):
        raise
    except Exception as exc:
        logger.warning("%s: the credential could not be read (%s)", label, type(exc).__name__)
        return None
    return token if isinstance(token, str) and token else None


def describe_error(response: httpx.Response, *, plan: bool = False) -> str:
    """A safe one-line description of an error response, for the UI.

    A documented plan error code is kept and explained (see
    :func:`app.services.llm.errors.plan_error_sentence`).
    """
    try:
        body = response.json()
    except ValueError:
        return explain_failure(response.status_code, None, None, plan=plan)
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not message and isinstance(body, dict):
        message = body.get("detail")
    return explain_failure(
        response.status_code,
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
        plan=plan,
    )
