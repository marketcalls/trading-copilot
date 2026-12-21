"""The ChatGPT plan's usage limit (acceptance fix D3).

In the acceptance run the limit arrived as an ``error`` event inside an HTTP
200 ``/v1/responses`` stream, so the tap (which only kept statuses >= 400)
never saw its code: the user got the upstream developer sentence as a
``model_error``. These tests pin down that the guarded transport reads the
code from the stream (in memory and over a real streamed body), that the
reset time is kept, that "Test model" stores this app's sentence, that the
provider's limit state is set and cleared, and that the API key is used for
a limit only after the user opted in (never silently).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.agents import sse
from app.agents.runner import _error_for, _RunFailedError
from app.services.llm import discovery, selection
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN, ModelProvider
from app.services.llm.chatgpt_plan import PLAN_POLICY, ChatGptPlanProvider
from app.services.llm.errors import PLAN_LIMIT_SENTENCE, explain_failure, plan_error_sentence
from app.services.llm.openai_key import OpenAIKeyProvider, save_key
from app.services.llm.registry import BoundModel, ProviderRegistry
from app.services.llm.transport import AsyncGuardedTransport, ResponseTap
from app.services.llm.usage_limit import (
    UNKNOWN_RESET_HOLD,
    SseErrorScanner,
    UsageLimitState,
    code_from_text,
    describe_reset,
    reset_time,
    stream_error,
)
from app.services.secrets_service import SecretsService
from tests.fakes.fake_responses import (
    PLAN_LIMIT_CODE,
    PLAN_LIMIT_MESSAGE,
    FakeResponses,
    StaticCredential,
    error,
    error_events,
    plan_limit,
    text,
)

PLAN_TOKEN = "fake-plan-token-limit"
API_KEY = "fake-api-key-limit-00000000"  # made up for tests
NOW = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _production_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm import endpoints

    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)


@pytest.fixture
def secrets(settings: Any) -> SecretsService:
    from app.core.crypto import DerivedKeys

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    return SecretsService(keys.secret_box)


# Reset times.


def test_reset_time_from_retry_after_seconds_and_date() -> None:
    assert reset_time(headers={"Retry-After": "120"}, now=NOW) == NOW + timedelta(seconds=120)
    dated = reset_time(headers={"retry-after": "Mon, 21 Dec 2026 03:00:00 GMT"}, now=NOW)
    assert dated == datetime(2026, 12, 21, 3, 0, tzinfo=UTC)
    assert reset_time(headers={"retry-after-ms": "1500"}, now=NOW) == NOW + timedelta(
        milliseconds=1500
    )


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("resets_in_seconds", 3600, NOW + timedelta(hours=1)),
        ("resets_at", int((NOW + timedelta(hours=2)).timestamp()), NOW + timedelta(hours=2)),
        ("resets_at", "2026-12-21T04:30:00Z", datetime(2026, 12, 21, 4, 30, tzinfo=UTC)),
    ],
)
def test_reset_time_from_error_fields(field: str, value: Any, expected: datetime) -> None:
    assert reset_time(payloads=({field: value},), now=NOW) == expected


def test_a_past_or_absurd_reset_time_is_unknown() -> None:
    assert reset_time(payloads=({"resets_at": "2020-01-01T00:00:00Z"},), now=NOW) is None
    assert reset_time(payloads=({"resets_in_seconds": 10**9},), now=NOW) is None
    assert reset_time(now=NOW) is None


def test_describe_reset() -> None:
    line = describe_reset(NOW + timedelta(hours=2, minutes=15), now=NOW)
    assert line == "You can try again after 2026-12-21 03:15 UTC (in about 2 h 15 min)."
    assert describe_reset(None) == ""


def test_the_limit_sentence_names_the_key_fallback_and_the_reset() -> None:
    assert "usage limit" in PLAN_LIMIT_SENTENCE and "OpenAI API key" in PLAN_LIMIT_SENTENCE
    soon = datetime.now(UTC) + timedelta(minutes=90)
    sentence = plan_error_sentence(PLAN_LIMIT_CODE, soon)
    assert sentence and sentence.startswith(PLAN_LIMIT_SENTENCE) and "try again after" in sentence
    line = explain_failure(None, PLAN_LIMIT_CODE, PLAN_LIMIT_MESSAGE, plan=True, retry_at=soon)
    assert line.startswith(PLAN_LIMIT_CODE + ":")
    assert "Ask the user" not in line
    for char in ("\u2014", "\u2013"):
        assert char not in line


def test_the_upstream_text_alone_implies_the_code() -> None:
    assert code_from_text(PLAN_LIMIT_MESSAGE) == PLAN_LIMIT_CODE
    assert code_from_text("Something else failed") is None


# The stream scanner.


def _sse_bytes(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


@pytest.mark.parametrize("kind", ["error", "response.failed"])
def test_scanner_reads_the_code_split_across_chunks(kind: str) -> None:
    found: list[Any] = []
    completed: list[bool] = []
    scanner = SseErrorScanner(found.append, lambda: completed.append(True))
    data = _sse_bytes(
        error_events("m", {"kind": kind, "code": PLAN_LIMIT_CODE, "message": "x", "resets_in": 60})
    )
    for start in range(0, len(data), 7):
        scanner.feed(data[start : start + 7])
    scanner.close()
    assert [f.code for f in found] == [PLAN_LIMIT_CODE]
    assert found[0].retry_at is not None
    assert completed == []


def test_stream_error_ignores_other_events() -> None:
    assert stream_error({"type": "response.output_text.delta", "delta": "error"}) is None
    assert stream_error({"type": "response.created", "response": {"error": None}}) is None


# The guarded transport, in memory and over a real (unread) streamed body.


class _ChunkedStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._data), 11):
            yield self._data[start : start + 11]


class _StreamingInner(httpx.AsyncBaseTransport):
    """Returns the SSE body as an unread stream, as a real network transport does."""

    def __init__(self, data: bytes, headers: dict[str, str] | None = None) -> None:
        self._data = data
        self._headers = {"content-type": "text/event-stream", **(headers or {})}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=self._headers, stream=_ChunkedStream(self._data))


async def _post_responses(transport: httpx.AsyncBaseTransport) -> bytes:
    async with (
        httpx.AsyncClient(transport=transport) as client,
        client.stream(
            "POST", "https://api.openai.com/v1/responses", json={"model": "m", "stream": True}
        ) as response,
    ):
        return b"".join([chunk async for chunk in response.aiter_raw()])


def test_transport_records_an_in_stream_limit_from_a_real_stream() -> None:
    state = UsageLimitState()
    tap = ResponseTap(usage_limit=state)
    events = error_events("m", {"kind": "error", "code": PLAN_LIMIT_CODE, "message": "x"})
    data = _sse_bytes(events)
    inner = _StreamingInner(data, headers={"retry-after": "1800"})
    transport = AsyncGuardedTransport(
        StaticCredential(PLAN_TOKEN), PLAN_POLICY, tap=tap, inner=inner
    )
    body = asyncio.run(_post_responses(transport))
    assert body == data  # the bytes pass through untouched
    assert tap.last_status is None and tap.has_error
    assert tap.last_error_code == PLAN_LIMIT_CODE
    assert state.active() is not None


def test_transport_records_the_limit_from_the_fake_and_a_completion_clears_it() -> None:
    fake = FakeResponses()
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=fake.async_transport()
    )
    fake.queue(plan_limit(resets_in_seconds=600))
    outcome = asyncio.run(provider.test_model("plan-alpha"))
    assert not outcome.ok and not outcome.auth_failed
    assert outcome.error and outcome.error.startswith(PLAN_LIMIT_CODE)
    assert "reached its usage limit" in outcome.error and "try again after" in outcome.error
    assert "Ask the user" not in outcome.error
    assert len(outcome.error) <= discovery.NOTE_LENGTH
    info = provider.usage_limit.active()
    assert info is not None and info.retry_at is not None
    fake.queue(text("ready"))
    assert asyncio.run(provider.test_model("plan-alpha")).ok
    assert provider.usage_limit.active() is None


def test_an_http_429_limit_keeps_retry_after() -> None:
    fake = FakeResponses()
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=fake.async_transport()
    )
    fake.queue(*[error(429, PLAN_LIMIT_CODE, "Slow down.", headers={"Retry-After": "900"})] * 3)
    outcome = asyncio.run(provider.test_model("plan-alpha"))
    assert outcome.error and "HTTP 429" in outcome.error and "try again after" in outcome.error
    assert provider.usage_limit.active() is not None


def test_limit_state_without_a_reset_expires_after_the_hold() -> None:
    clock = [NOW]
    state = UsageLimitState(clock=lambda: clock[0])
    state.hit(None)
    assert state.active() is not None
    clock[0] = NOW + UNKNOWN_RESET_HOLD
    assert state.active() is None
    state.hit(NOW + UNKNOWN_RESET_HOLD + timedelta(minutes=5))
    assert state.active() is not None
    clock[0] = NOW + UNKNOWN_RESET_HOLD + timedelta(minutes=5)
    assert state.active() is None


# The runner's error payload.


def test_error_for_maps_an_in_stream_limit_to_a_plan_error_with_the_key_action() -> None:
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=FakeResponses().async_transport()
    )
    model = provider.build_agno_model("plan-alpha")
    bound = BoundModel(provider=PROVIDER_PLAN, slug="plan-alpha", source="default", model=model)
    assert model.copilot_wiring is not None
    found = stream_error(
        {"type": "error", "error": {"code": PLAN_LIMIT_CODE, "resets_in_seconds": 3600}}
    )
    assert found is not None
    model.copilot_wiring.tap.record_stream_error(found)
    payload = _error_for(_RunFailedError(PLAN_LIMIT_MESSAGE), bound)
    assert payload["code"] == sse.PLAN_ERROR
    assert "reached its usage limit" in payload["text"] and "Ask the user" not in payload["text"]
    assert payload["action_label"] == "Add an OpenAI API key"
    assert payload["action_href"].startswith("/settings?tab=models")
    assert payload["retry_at"]


def test_error_for_recognises_the_bare_upstream_sentence_without_a_tap() -> None:
    payload = _error_for(_RunFailedError(PLAN_LIMIT_MESSAGE), None)
    assert payload["code"] == sse.PLAN_ERROR
    assert payload["text"].endswith(PLAN_LIMIT_SENTENCE)
    assert payload["action_label"] == "Add an OpenAI API key"


# The API key is used for a limit only after the user opted in.


def _providers(
    fake: FakeResponses, session_factory: sessionmaker[Session], secrets: SecretsService
) -> list[ModelProvider]:
    return [
        ChatGptPlanProvider(
            credential=StaticCredential(PLAN_TOKEN), async_inner=fake.async_transport()
        ),
        OpenAIKeyProvider(session_factory, secrets, async_inner=fake.async_transport()),
    ]


def test_the_key_is_used_for_a_plan_limit_only_when_the_user_opted_in(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    with session_factory() as db:
        save_key(db, secrets, API_KEY)
        db.commit()
    providers = _providers(fake, session_factory, secrets)
    registry = ProviderRegistry(providers, session_factory)
    names = [p.name for p in asyncio.run(registry.candidates())]
    assert names == [PROVIDER_PLAN, PROVIDER_KEY]
    plan = providers[0]
    assert isinstance(plan, ChatGptPlanProvider)
    plan.usage_limit.hit(None)
    # Not opted in: the plan is still tried and its limit is reported.
    names = [p.name for p in asyncio.run(registry.candidates())]
    assert names == [PROVIDER_PLAN, PROVIDER_KEY]
    with session_factory() as db:
        selection.set_limit_fallback(db, True)
        db.commit()
    assert [p.name for p in asyncio.run(registry.candidates())] == [PROVIDER_KEY]
    plan.usage_limit.clear()
    names = [p.name for p in asyncio.run(registry.candidates())]
    assert names == [PROVIDER_PLAN, PROVIDER_KEY]


def test_a_limited_plan_without_a_key_is_still_tried(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    providers = _providers(fake, session_factory, secrets)
    registry = ProviderRegistry(providers, session_factory)
    with session_factory() as db:
        selection.set_limit_fallback(db, True)
        db.commit()
    plan = providers[0]
    assert isinstance(plan, ChatGptPlanProvider)
    plan.usage_limit.hit(None)
    assert [p.name for p in asyncio.run(registry.candidates())] == [PROVIDER_PLAN]
