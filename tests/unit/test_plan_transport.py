"""The ChatGPT plan rules (enforce) and the guarded transport.

Every request in these tests is served in memory by tests/fakes/fake_responses.py;
nothing reaches the network. Tokens are throwaway strings made up here.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.services.llm import endpoints
from app.services.llm.chatgpt_plan import (
    AUDIO_SENTENCE,
    PLAN_POLICY,
    STREAM_ONLY_SENTENCE,
    UNSUPPORTED_FIELDS,
    enforce,
)
from app.services.llm.errors import PlanRequestError
from app.services.llm.openai_key import KEY_POLICY
from app.services.llm.transport import (
    CODE_ENDPOINT,
    CODE_NOT_SIGNED_IN,
    REFUSED_HEADER,
    AsyncGuardedTransport,
    GuardedTransport,
    endpoint_allowed,
)
from tests.fakes.fake_responses import FakeResponses, StaticCredential

TOKEN = "fake-plan-token-abc123"  # made up for tests, never a real token
BASE = "https://api.openai.com/v1"


@pytest.fixture(autouse=True)
def _production_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)


def _body(**extra: Any) -> dict[str, Any]:
    return {"model": "plan-alpha", "input": "hi", "stream": True, **extra}


# enforce: one test per rule.


def test_store_false_and_stream_true_forced() -> None:
    shaped = enforce({"model": "m", "input": "hi", "store": True, "stream": False})
    assert shaped["store"] is False
    assert shaped["stream"] is True


@pytest.mark.parametrize("field", sorted(UNSUPPORTED_FIELDS))
def test_every_unsupported_field_is_dropped(field: str) -> None:
    shaped = enforce(_body(**{field: 1}))
    assert field not in shaped


def test_named_unsupported_fields_are_in_the_one_list() -> None:
    for name in (
        "temperature",
        "top_p",
        "max_output_tokens",
        "metadata",
        "service_tier",
        "previous_response_id",
    ):
        assert name in UNSUPPORTED_FIELDS


def test_system_and_developer_text_move_into_instructions() -> None:
    body = _body(
        instructions="base rules",
        input=[
            {"role": "developer", "content": "be brief"},
            {"role": "system", "content": [{"type": "input_text", "text": "use INR"}]},
            {"role": "user", "content": "hello"},
            {"type": "message", "role": "developer", "content": "late note"},
        ],
    )
    shaped = enforce(body)
    assert shaped["instructions"] == "base rules\n\nbe brief\n\nuse INR\n\nlate note"
    assert all(item.get("role") not in ("system", "developer") for item in shaped["input"])
    assert shaped["input"] == [{"role": "user", "content": "hello"}]


def test_string_input_becomes_a_user_message() -> None:
    shaped = enforce(_body(input="hello"))
    assert shaped["input"] == [{"type": "message", "role": "user", "content": "hello"}]


def test_only_function_tools_are_kept() -> None:
    body = _body(
        tools=[
            {"type": "function", "name": "get_bars", "parameters": {}},
            {"type": "web_search_preview"},
            {"type": "file_search", "vector_store_ids": ["x"]},
            {"type": "function", "function": {"name": "nested", "parameters": {}}},
        ],
        tool_choice="auto",
    )
    shaped = enforce(body)
    assert [t["name"] for t in shaped["tools"]] == ["get_bars", "nested"]
    assert all(t["type"] == "function" for t in shaped["tools"])
    assert shaped["tool_choice"] == "auto"


def test_no_function_tools_removes_tool_fields() -> None:
    shaped = enforce(
        _body(tools=[{"type": "web_search_preview"}], tool_choice="auto", parallel_tool_calls=True)
    )
    for key in ("tools", "tool_choice", "parallel_tool_calls"):
        assert key not in shaped


@pytest.mark.parametrize(
    "body",
    [
        _body(input=[{"type": "input_audio", "input_audio": {"data": "AAAA"}}]),
        _body(input=[{"role": "user", "content": [{"type": "input_audio", "data": "AA"}]}]),
        _body(audio={"voice": "x"}),
        _body(modalities=["text", "audio"]),
    ],
)
def test_audio_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(PlanRequestError, match="audio"):
        enforce(body)


def test_images_are_not_blocked_by_enforce() -> None:
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    shaped = enforce(_body(input=[{"role": "user", "content": [image]}]))
    assert shaped["input"][0]["content"] == [image]


def test_enforce_does_not_mutate_its_input() -> None:
    body = _body(temperature=0.5, input=[{"role": "system", "content": "x"}])
    snapshot = json.dumps(body, sort_keys=True)
    enforce(body)
    assert json.dumps(body, sort_keys=True) == snapshot


@pytest.mark.parametrize(
    "body",
    [
        "not a mapping",
        _body(input=42),
        _body(input=[1, 2]),
        _body(instructions=["x"]),
        _body(input=[{"role": "system", "content": [{"type": "input_image"}]}]),
        _body(tools="nope"),
    ],
)
def test_unreadable_bodies_are_refused(body: Any) -> None:
    with pytest.raises(PlanRequestError):
        enforce(body)


# The transport.


def _plan_transport(
    fake: FakeResponses, token: str | None = TOKEN
) -> tuple[GuardedTransport, StaticCredential]:
    credential = StaticCredential(token)
    return GuardedTransport(credential, PLAN_POLICY, inner=fake.sync_transport()), credential


def _post(transport: httpx.BaseTransport, url: str, body: Any, **headers: str) -> httpx.Response:
    with httpx.Client(transport=transport) as client:
        return client.post(url, json=body, headers=headers)


def test_bearer_is_injected_fresh_on_every_request() -> None:
    fake = FakeResponses()
    transport, credential = _plan_transport(fake)
    with httpx.Client(transport=transport) as client:
        client.post(f"{BASE}/responses", json=_body(), headers={"Authorization": "Bearer sdk-x"})
        credential.token = "fake-rotated-token"
        client.post(f"{BASE}/responses", json=_body())
    assert [r.bearer for r in fake.requests] == [TOKEN, "fake-rotated-token"]
    assert credential.calls == 2


def test_rules_are_applied_on_the_wire() -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake)
    response = _post(
        transport,
        f"{BASE}/responses",
        _body(
            temperature=0.2,
            top_p=0.9,
            max_output_tokens=10,
            metadata={"a": "b"},
            service_tier="flex",
            previous_response_id="resp_1",
            input=[{"role": "developer", "content": "rules"}, {"role": "user", "content": "q"}],
        ),
    )
    assert response.status_code == 200
    sent = fake.bodies()[0]
    assert sent["store"] is False and sent["stream"] is True
    assert sent["instructions"] == "rules"
    for name in ("temperature", "top_p", "max_output_tokens", "metadata", "service_tier"):
        assert name not in sent
    assert "previous_response_id" not in sent


def test_identity_headers_are_stripped() -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake)
    _post(
        transport,
        f"{BASE}/responses",
        _body(),
        **{"ChatGPT-Account-Id": "acct", "originator": "codex", "OpenAI-Organization": "org"},
    )
    headers = fake.requests[0].headers
    for name in ("chatgpt-account-id", "originator", "openai-organization"):
        assert name not in headers
    assert headers["authorization"] == f"Bearer {TOKEN}"


def test_non_streaming_request_is_refused_locally() -> None:
    fake = FakeResponses()
    transport, credential = _plan_transport(fake)
    response = _post(transport, f"{BASE}/responses", {"model": "m", "input": "hi"})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == STREAM_ONLY_SENTENCE
    assert fake.requests == []
    assert credential.calls == 0  # refused before the token is read


def test_audio_request_is_refused_locally() -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake)
    response = _post(transport, f"{BASE}/responses", _body(audio={"voice": "a"}))
    assert response.status_code == 400
    assert response.json()["error"]["message"] == AUDIO_SENTENCE
    assert fake.requests == []


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "https://evil.example.com/v1/responses"),
        ("POST", "http://api.openai.com/v1/responses"),
        ("POST", "https://api.openai.com:8443/v1/responses"),
        ("POST", "https://api.openai.com/v1/chat/completions"),
        ("POST", "https://api.openai.com/v1/responses/compact"),
        ("POST", "https://api.openai.com/v1/files"),
        ("GET", "https://api.openai.com/v1/responses"),
        ("DELETE", "https://api.openai.com/v1/models"),
        ("POST", "https://api.openai.com/v1/models"),
        ("GET", "https://api.openai.com/v1/models?after=x"),
        ("POST", "https://chatgpt.com/backend-api/codex/responses"),
        ("POST", "https://auth.openai.com/v1/responses"),
    ],
)
def test_other_hosts_paths_and_methods_are_refused(method: str, url: str) -> None:
    fake = FakeResponses()
    transport, credential = _plan_transport(fake)
    with httpx.Client(transport=transport) as client:
        response = client.request(method, url, json=_body())
    assert response.status_code == 400
    assert response.headers[REFUSED_HEADER] == CODE_ENDPOINT
    assert fake.requests == []
    assert credential.calls == 0
    assert TOKEN not in response.text


def test_endpoint_allow_list() -> None:
    assert endpoint_allowed("POST", httpx.URL(f"{BASE}/responses"))
    assert endpoint_allowed("GET", httpx.URL(f"{BASE}/models"))
    assert not endpoint_allowed("GET", httpx.URL("https://user:pw@api.openai.com/v1/models"))


def test_models_get_is_allowed_and_carries_the_bearer() -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake)
    with httpx.Client(transport=transport) as client:
        response = client.get(f"{BASE}/models")
    assert response.status_code == 200
    assert fake.requests[0].bearer == TOKEN


def test_not_signed_in_is_a_local_401() -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake, token=None)
    response = _post(transport, f"{BASE}/responses", _body())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == CODE_NOT_SIGNED_IN
    assert fake.requests == []
    assert transport.tap.auth_failed


def test_credential_errors_never_leak_into_responses() -> None:
    class Exploding:
        def get(self) -> str:
            raise RuntimeError(f"refresh failed for {TOKEN}")

        async def aget(self) -> str:
            raise RuntimeError(f"refresh failed for {TOKEN}")

    fake = FakeResponses()
    transport = GuardedTransport(Exploding(), PLAN_POLICY, inner=fake.sync_transport())
    response = _post(transport, f"{BASE}/responses", _body())
    assert response.status_code == 401
    assert TOKEN not in response.text


def test_upstream_errors_are_recorded_in_the_tap() -> None:
    fake = FakeResponses(tokens={"another-token"})
    transport, _ = _plan_transport(fake)
    response = _post(transport, f"{BASE}/responses", _body())
    assert response.status_code == 401
    assert transport.tap.last_status == 401
    assert transport.tap.last_error_code == "invalid_api_key"
    assert transport.tap.auth_failed


def test_no_token_in_any_refusal_or_log(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeResponses()
    transport, _ = _plan_transport(fake)
    caplog.set_level("DEBUG")
    bodies = [
        _post(transport, "https://evil.example.com/v1/responses", _body()).text,
        _post(transport, f"{BASE}/responses", {"model": "m"}).text,
        _post(transport, f"{BASE}/responses", _body(audio={})).text,
    ]
    for text in [*bodies, caplog.text]:
        assert TOKEN not in text


def test_async_transport_applies_the_same_rules() -> None:
    fake = FakeResponses()
    credential = StaticCredential(TOKEN)
    transport = AsyncGuardedTransport(credential, PLAN_POLICY, inner=fake.async_transport())

    async def run() -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=transport) as client:
            ok = await client.post(f"{BASE}/responses", json=_body(temperature=1))
            bad = await client.post("https://evil.example.com/v1/responses", json=_body())
            unstreamed = await client.post(f"{BASE}/responses", json={"model": "m"})
            return [ok, bad, unstreamed]

    ok, bad, unstreamed = asyncio.run(run())
    assert ok.status_code == 200
    assert bad.status_code == 400 and unstreamed.status_code == 400
    assert len(fake.requests) == 1
    assert fake.requests[0].bearer == TOKEN
    assert "temperature" not in fake.bodies()[0]


def test_api_key_policy_does_not_apply_plan_rules() -> None:
    fake = FakeResponses()
    transport = GuardedTransport(
        StaticCredential("fake-api-key-000000000000"), KEY_POLICY, inner=fake.sync_transport()
    )
    response = _post(transport, f"{BASE}/responses", {"model": "m", "input": "x", "top_p": 1})
    assert response.status_code == 400  # the fake itself wants stream; the key path allows it
    assert fake.bodies()[0]["top_p"] == 1
    refused = _post(transport, "https://evil.example.com/v1/responses", _body())
    assert refused.headers[REFUSED_HEADER] == CODE_ENDPOINT
