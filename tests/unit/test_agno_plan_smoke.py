"""Agno smoke test: an Agent with one function tool through the plan transport.

The fake Responses server first answers with a function call, Agno runs the
tool, sends the result back (stateless: store false, full history, no
previous_response_id), and the fake answers with the final text.
"""

from __future__ import annotations

import asyncio
from typing import Any

from agno.agent import Agent
from agno.run.agent import RunEvent

from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from tests.fakes.fake_responses import FakeResponses, StaticCredential, text, tool_call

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


def _agent(fake: FakeResponses) -> Agent:
    provider = ChatGptPlanProvider(
        credential=StaticCredential(TOKEN),
        sync_inner=fake.sync_transport(),
        async_inner=fake.async_transport(),
    )
    return Agent(
        model=provider.build_agno_model("plan-alpha", role="analyst"),
        tools=[get_last_close],
        instructions="You analyse charts. Never place orders.",
        stream=True,
        telemetry=False,
        store_media=False,
        markdown=False,
    )


def _check_wire(fake: FakeResponses) -> None:
    first, second = fake.bodies()
    for body in (first, second):
        assert body["model"] == "plan-alpha"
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


def test_sync_streamed_run_with_a_tool_call() -> None:
    calls.clear()
    fake = FakeResponses()
    fake.queue(
        tool_call("get_last_close", symbol="NIFTY", timeframe="D"),
        text("NIFTY closed ", "at 24000."),
    )
    events = list(_agent(fake).run("What did NIFTY close at?", stream=True, stream_events=True))
    content = "".join(
        e.content for e in events if e.event == RunEvent.run_content.value and e.content
    )
    tool_events = [e for e in events if e.event == RunEvent.tool_call_completed.value]
    assert calls == [{"symbol": "NIFTY", "timeframe": "D"}]
    assert tool_events and tool_events[0].tool.tool_name == "get_last_close"
    assert content == "NIFTY closed at 24000."
    assert not [e for e in events if e.event == RunEvent.run_error.value]
    _check_wire(fake)


def test_async_streamed_run_with_a_tool_call() -> None:
    calls.clear()
    fake = FakeResponses()
    fake.queue(
        tool_call("get_last_close", symbol="NIFTY", timeframe="D"),
        text("Done: ", "24000."),
    )

    async def run() -> list[Any]:
        return [e async for e in _agent(fake).arun("NIFTY close?", stream=True, stream_events=True)]

    events = asyncio.run(run())
    content = "".join(
        e.content for e in events if e.event == RunEvent.run_content.value and e.content
    )
    completed = [e for e in events if e.event == RunEvent.run_completed.value]
    assert calls == [{"symbol": "NIFTY", "timeframe": "D"}]
    assert content == "Done: 24000."
    assert completed
    _check_wire(fake)
