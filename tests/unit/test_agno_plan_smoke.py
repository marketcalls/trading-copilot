"""Agno smoke test: an Agent with one function tool through the plan transport.

The fake Responses server first answers with a function call, Agno runs the
tool, sends the result back (stateless: store false, full history, no
previous_response_id), and the fake answers with the final text.

Agno changes the request body by slug: ids starting gpt-5 (and o3, o4-mini)
are treated as reasoning models, so with store false it asks for
``include: ["reasoning.encrypted_content"]`` and replays the returned
reasoning items in later turns. Every real plan slug is gpt-5.x or gpt-6.x,
so both families run here, with the fake returning encrypted reasoning.
The plan rules (chatgpt_plan.enforce) keep that include and keep reasoning
items that carry encrypted_content: stateless reasoning needs them.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from agno.agent import Agent
from agno.run.agent import RunEvent

from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from tests.fakes.fake_responses import (
    FakeResponses,
    StaticCredential,
    text,
    tool_call,
    with_reasoning,
)

TOKEN = "fake-plan-token-smoke"
calls: list[dict[str, Any]] = []


def get_last_close(symbol: str, timeframe: str) -> str:
    """Return the last close of a symbol on a timeframe.

    Args:
        symbol: Trading symbol, for example NIFTY.
        timeframe: Timeframe code, for example D.
    """
    calls.append({"symbol": symbol, "timeframe": timeframe})
    return f"{symbol} {timeframe} close 24000"


SLUGS = ["plan-alpha", "gpt-5.5", "gpt-6.1"]
INCLUDE = ["reasoning.encrypted_content"]


def _agent(fake: FakeResponses, slug: str = "plan-alpha", **extra: Any) -> Agent:
    provider = ChatGptPlanProvider(
        credential=StaticCredential(TOKEN),
        sync_inner=fake.sync_transport(),
        async_inner=fake.async_transport(),
    )
    return Agent(
        model=provider.build_agno_model(slug, role="analyst"),
        tools=[get_last_close],
        instructions="You analyse charts. Never place orders.",
        stream=True,
        telemetry=False,
        store_media=False,
        markdown=False,
        **extra,
    )


def _wants_include(slug: str) -> bool:
    # Agno 3.0.5 _using_reasoning_model: gpt-5, o3 and o4-mini prefixes.
    return slug.startswith(("gpt-5", "o3", "o4-mini"))


def _check_wire(fake: FakeResponses, slug: str = "plan-alpha") -> None:
    first, second = fake.bodies()
    for body in (first, second):
        assert body["model"] == slug
        if _wants_include(slug):
            assert body["include"] == INCLUDE
        else:
            assert "include" not in body
        for item in body["input"]:
            if item.get("type") == "reasoning":
                assert item.get("encrypted_content")
        assert body["store"] is False and body["stream"] is True
        assert "previous_response_id" not in body and "temperature" not in body
        assert "Never place orders." in body["instructions"]
        assert all(i.get("role") not in ("system", "developer") for i in body["input"])
        assert [t["name"] for t in body["tools"]] == ["get_last_close"]
        assert body["tools"][0]["type"] == "function"
    outputs = [i for i in second["input"] if i.get("type") == "function_call_output"]
    assert outputs and outputs[0]["output"] == "NIFTY D close 24000"
    assert any(i.get("type") == "function_call" for i in second["input"])
    assert {r.bearer for r in fake.requests} == {TOKEN}


@pytest.mark.parametrize("slug", SLUGS)
def test_sync_streamed_run_with_a_tool_call(slug: str) -> None:
    calls.clear()
    fake = FakeResponses()
    fake.queue(
        with_reasoning(tool_call("get_last_close", symbol="NIFTY", timeframe="D")),
        with_reasoning(text("NIFTY closed ", "at 24000.")),
    )
    events = list(
        _agent(fake, slug).run("What did NIFTY close at?", stream=True, stream_events=True)
    )
    content = "".join(
        e.content for e in events if e.event == RunEvent.run_content.value and e.content
    )
    tool_events = [e for e in events if e.event == RunEvent.tool_call_completed.value]
    assert calls == [{"symbol": "NIFTY", "timeframe": "D"}]
    assert tool_events and tool_events[0].tool.tool_name == "get_last_close"
    assert content == "NIFTY closed at 24000."
    assert not [e for e in events if e.event == RunEvent.run_error.value]
    _check_wire(fake, slug)


@pytest.mark.parametrize("slug", SLUGS)
def test_async_streamed_run_with_a_tool_call(slug: str) -> None:
    calls.clear()
    fake = FakeResponses()
    fake.queue(
        with_reasoning(tool_call("get_last_close", symbol="NIFTY", timeframe="D")),
        text("Done: ", "24000."),
    )

    async def run() -> list[Any]:
        agent = _agent(fake, slug)
        return [e async for e in agent.arun("NIFTY close?", stream=True, stream_events=True)]

    events = asyncio.run(run())
    content = "".join(
        e.content for e in events if e.event == RunEvent.run_content.value and e.content
    )
    completed = [e for e in events if e.event == RunEvent.run_completed.value]
    assert calls == [{"symbol": "NIFTY", "timeframe": "D"}]
    assert content == "Done: 24000."
    assert completed
    _check_wire(fake, slug)


@pytest.mark.parametrize("slug", ["gpt-5.5", "gpt-6.1"])
def test_reasoning_items_are_replayed_in_a_later_turn(slug: str) -> None:
    """The second run carries the first run's encrypted reasoning, statelessly."""
    from agno.db.in_memory import InMemoryDb

    calls.clear()
    fake = FakeResponses()
    fake.queue(
        with_reasoning(tool_call("get_last_close", symbol="NIFTY", timeframe="D")),
        with_reasoning(text("24000."), "enc_turn_one"),
        text("Still 24000."),
    )
    agent = _agent(fake, slug, db=InMemoryDb(), add_history_to_context=True)
    list(agent.run("NIFTY close?", stream=True))
    list(agent.run("And now?", stream=True))
    third = fake.bodies()[2]
    assert third["store"] is False and "previous_response_id" not in third
    reasoning = [i for i in third["input"] if i.get("type") == "reasoning"]
    if _wants_include(slug):
        assert third["include"] == INCLUDE
        assert [r["encrypted_content"] for r in reasoning] == ["enc_turn_one"]
    # Whatever Agno replays reaches the plan only with its encrypted content.
    assert all(r.get("encrypted_content") for r in reasoning)
    # The history is complete: the earlier call and its output are resent.
    assert any(i.get("type") == "function_call_output" for i in third["input"])
