"""The plan transport's two hard limits, seen from where Phase 5 will stand.

The transport unit tests (test_plan_transport.py) call the guarded httpx
transport directly. These go one level up and use the objects an agent gets
from the provider: an Agno ``Agent`` built on the plan model and the OpenAI
SDK client that model builds. Whatever a caller does at that level, a request
that is not streamed, or that is aimed at any host other than the API base
(``https://api.openai.com/v1`` in production), never reaches the network: the
fake server sees nothing and the bearer is never even read.
"""

from __future__ import annotations

import asyncio
from typing import Any

import openai
import pytest
from agno.agent import Agent
from agno.run.base import RunStatus

from app.services.llm import endpoints
from app.services.llm.chatgpt_plan import STREAM_ONLY_SENTENCE, ChatGptPlanProvider
from app.services.llm.errors import PlanRequestError
from app.services.llm.transport import CODE_ENDPOINT, REFUSED_HEADER
from tests.fakes.fake_responses import FakeResponses, StaticCredential, text

TOKEN = "fake-plan-token-guard"  # made up for tests

FOREIGN_BASES = [
    "https://evil.example.com/v1",
    # Look-alikes: the host must equal api.openai.com, not merely contain it.
    "https://api.openai.com.evil.example/v1",
    "https://evil.example/api.openai.com/v1",
    "https://api-openai.com/v1",
    # Right host, wrong scheme or port.
    "http://api.openai.com/v1",
    "https://api.openai.com:444/v1",
    # Same OpenAI family, still not the API base.
    "https://chatgpt.com/backend-api/codex",
    "https://auth.openai.com/v1",
]


def _provider(fake: FakeResponses) -> tuple[ChatGptPlanProvider, StaticCredential]:
    credential = StaticCredential(TOKEN)
    provider = ChatGptPlanProvider(
        credential=credential,
        sync_inner=fake.sync_transport(),
        async_inner=fake.async_transport(),
    )
    return provider, credential


def test_production_base_is_the_only_allowed_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Outside test mode no override is honoured, so the base is OpenAI's API.
    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)
    assert endpoints.api_base() == "https://api.openai.com/v1"


def test_agent_without_streaming_is_refused_before_any_request() -> None:
    fake = FakeResponses()
    fake.queue(text("should never be sent"))
    provider, credential = _provider(fake)
    agent = Agent(
        model=provider.build_agno_model("plan-alpha", role="analyst"),
        stream=False,
        telemetry=False,
        store_media=False,
    )
    # Agno either raises the refusal or reports it as a failed run; both are
    # fine as long as nothing was sent and the user sees the plan's sentence.
    try:
        output = agent.run("hello")
    except PlanRequestError as exc:
        assert str(exc) == STREAM_ONLY_SENTENCE
    else:
        assert output.status == RunStatus.error
        assert STREAM_ONLY_SENTENCE in str(output.content)
    assert fake.requests == []
    assert credential.calls == 0
    assert fake.pending == 1


def test_async_agent_without_streaming_is_refused_before_any_request() -> None:
    fake = FakeResponses()
    provider, credential = _provider(fake)
    agent = Agent(
        model=provider.build_agno_model("plan-alpha"),
        stream=False,
        telemetry=False,
        store_media=False,
    )

    async def run() -> Any:
        return await agent.arun("hello")

    try:
        output = asyncio.run(run())
    except PlanRequestError as exc:
        assert str(exc) == STREAM_ONLY_SENTENCE
    else:
        assert output.status == RunStatus.error
        assert STREAM_ONLY_SENTENCE in str(output.content)
    assert fake.requests == []
    assert credential.calls == 0


def test_sdk_create_without_stream_is_refused_on_the_wire() -> None:
    # The second layer: even a direct SDK call that skips Agno's invoke() is
    # refused by the transport, locally and without reading the token.
    fake = FakeResponses()
    provider, credential = _provider(fake)
    client = provider.build_agno_model("plan-alpha").get_client()
    with pytest.raises(openai.BadRequestError) as caught:
        client.responses.create(model="plan-alpha", input="hello")
    assert STREAM_ONLY_SENTENCE in str(caught.value)
    assert fake.requests == []
    assert credential.calls == 0


@pytest.mark.parametrize("base", FOREIGN_BASES)
def test_sdk_client_pointed_elsewhere_is_refused(base: str) -> None:
    fake = FakeResponses()
    provider, credential = _provider(fake)
    client = provider.build_agno_model("plan-alpha").get_client().with_options(base_url=base)
    with pytest.raises(openai.BadRequestError) as caught:
        client.responses.create(model="plan-alpha", input="hello", stream=True)
    assert caught.value.response.headers.get(REFUSED_HEADER) == CODE_ENDPOINT
    assert TOKEN not in str(caught.value)
    assert fake.requests == []
    assert credential.calls == 0


@pytest.mark.parametrize("base", FOREIGN_BASES)
def test_async_sdk_client_pointed_elsewhere_is_refused(base: str) -> None:
    fake = FakeResponses()
    provider, credential = _provider(fake)
    model = provider.build_agno_model("plan-alpha")

    async def run() -> None:
        client = model.get_async_client().with_options(base_url=base)
        await client.responses.create(model="plan-alpha", input="hello", stream=True)

    with pytest.raises(openai.BadRequestError) as caught:
        asyncio.run(run())
    assert caught.value.response.headers.get(REFUSED_HEADER) == CODE_ENDPOINT
    assert fake.requests == []
    assert credential.calls == 0


def test_the_real_base_still_works_through_the_same_client() -> None:
    # Control for the refusals above: the same client on the API base streams.
    fake = FakeResponses()
    fake.queue(text("ready"))
    provider, credential = _provider(fake)
    client = provider.build_agno_model("plan-alpha").get_client()
    stream = client.responses.create(model="plan-alpha", input="hello", stream=True)
    deltas = [e.delta for e in stream if getattr(e, "type", "") == "response.output_text.delta"]
    assert "".join(deltas) == "ready"
    assert len(fake.requests) == 1
    assert fake.requests[0].bearer == TOKEN
    assert credential.calls == 1
