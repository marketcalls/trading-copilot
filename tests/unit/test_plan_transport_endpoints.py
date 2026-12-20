"""Endpoint selection, the test-only override, and the Agno model wrapper."""

from __future__ import annotations

import asyncio

import pytest
from agno.models.message import Message

from app.services.llm import endpoints
from app.services.llm.agno_model import GuardedResponses
from app.services.llm.chatgpt_plan import STREAM_ONLY_SENTENCE, ChatGptPlanProvider
from app.services.llm.errors import PlanRequestError
from tests.fakes.fake_responses import FakeResponses, StaticCredential, text

TOKEN = "fake-plan-token-endpoints"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (endpoints.ENV_MODE, endpoints.TEST_API_BASE_ENV, "COPILOT_TEST_SIWC_ISSUER"):
        monkeypatch.delenv(name, raising=False)


def test_production_base_is_the_openai_api() -> None:
    assert endpoints.api_base() == "https://api.openai.com/v1"
    assert endpoints.responses_url() == "https://api.openai.com/v1/responses"
    assert endpoints.models_url() == "https://api.openai.com/v1/models"


def test_override_is_ignored_outside_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://127.0.0.1:9999/v1")
    assert endpoints.api_base() == endpoints.OPENAI_API_BASE
    monkeypatch.setenv(endpoints.ENV_MODE, "production")
    assert endpoints.api_base() == endpoints.OPENAI_API_BASE


def test_override_is_honoured_in_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://127.0.0.1:9999/v1/")
    assert endpoints.api_base() == "http://127.0.0.1:9999/v1"


@pytest.mark.parametrize(
    "value",
    [
        "https://evil.example.com/v1",
        "http://10.0.0.5:9999/v1",
        "http://127.0.0.1/v1",
        "http://user:pw@127.0.0.1:9999/v1",
        "http://127.0.0.1:9999/v1?x=1",
        "ftp://127.0.0.1:9999",
    ],
)
def test_non_local_overrides_are_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # Fail fast in test mode: silently falling back would send a test's
    # requests to the real OpenAI.
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, value)
    with pytest.raises(ValueError, match="localhost"):
        endpoints.api_base()


def test_overrides_are_ignored_outside_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "https://evil.example.com/v1")
    assert endpoints.api_base() == endpoints.OPENAI_API_BASE


def test_a_bad_issuer_override_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)
    monkeypatch.setenv("COPILOT_TEST_SIWC_ISSUER", "https://evil.example.com")
    with pytest.raises(ValueError):
        endpoints.api_base()


def test_localhost_override_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://localhost:8765/v1")
    assert endpoints.api_base() == "http://localhost:8765/v1"


def test_real_http_server_through_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeResponses()
    fake.queue(text("ready"))
    with fake.serve() as base_url:
        for name, value in fake.env(base_url).items():
            monkeypatch.setenv(name, value)
        provider = ChatGptPlanProvider(credential=StaticCredential(TOKEN))
        models = asyncio.run(provider.list_models())
        outcome = asyncio.run(provider.test_model("plan-alpha"))
    assert [m.slug for m in models] == ["plan-alpha", "plan-beta"]
    assert outcome.ok and outcome.first_words == "ready"
    assert {r.bearer for r in fake.requests} == {TOKEN}


def test_requests_outside_the_override_are_refused_in_test_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeResponses()
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://127.0.0.1:1/v1")
    provider = ChatGptPlanProvider(
        credential=StaticCredential(TOKEN), async_inner=fake.async_transport()
    )
    # The real OpenAI origin is not the configured base now, so it is refused.
    model = provider.build_agno_model("plan-alpha")
    assert isinstance(model, GuardedResponses)

    async def call() -> int:
        client = provider.guarded_client()
        async with client:
            response = await client.get("https://api.openai.com/v1/models")
            return response.status_code

    assert asyncio.run(call()) == 400
    assert fake.requests == []


def test_build_model_does_no_network_and_reads_no_credential() -> None:
    credential = StaticCredential(TOKEN)
    fake = FakeResponses()
    provider = ChatGptPlanProvider(credential=credential, sync_inner=fake.sync_transport())
    model = provider.build_agno_model("plan-alpha", role="analyst")
    assert model.id == "plan-alpha"
    assert model.store is False
    assert model.temperature is None and model.top_p is None
    assert model.copilot_role == "analyst"
    assert credential.calls == 0 and fake.requests == []


def test_plan_model_refuses_unstreamed_invoke() -> None:
    provider = ChatGptPlanProvider(credential=StaticCredential(TOKEN))
    model = provider.build_agno_model("plan-alpha")
    assistant = Message(role="assistant")
    with pytest.raises(PlanRequestError, match=STREAM_ONLY_SENTENCE):
        model.invoke(messages=[Message(role="user", content="hi")], assistant_message=assistant)
    with pytest.raises(PlanRequestError):
        asyncio.run(
            model.ainvoke(
                messages=[Message(role="user", content="hi")], assistant_message=assistant
            )
        )


def test_placeholder_key_never_reaches_the_server() -> None:
    fake = FakeResponses()
    fake.queue(text("ok"))
    provider = ChatGptPlanProvider(
        credential=StaticCredential(TOKEN), async_inner=fake.async_transport()
    )
    asyncio.run(provider.test_model("plan-alpha"))
    assert fake.requests[0].bearer == TOKEN
    assert "copilot-placeholder" not in str(fake.requests[0].headers)
