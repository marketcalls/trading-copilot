"""The turn runner with a scripted stand-in for the Agno agent.

Covers what the HTTP tests cannot drive deterministically: stopping a turn
mid-stream (cooperative stop and the cancel backstop), run errors, provider
fallback on an auth refusal, and the small helpers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.agents import analyst, runner, sse
from app.agents.runner import ChatRunner, RunnerDeps, TurnRegistry, TurnRequest
from app.db.models import ChatMessage
from app.db.repositories import chat as chat_repo
from app.db.repositories import users as users_repo
from app.services.llm.errors import ProviderAuthError
from app.services.llm.registry import BoundModel
from app.services.settings_service import SettingsService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(120)


class FakeGateway:
    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        return {"symbol": symbol, "exchange": exchange, "tick_size": 0.05, "lot_size": 1}


class FakeProvider:
    def __init__(self, key: str) -> None:
        self.key = key


class FakeRegistry:
    def __init__(self, providers: list[FakeProvider]) -> None:
        self.providers = providers
        self.bound: list[str] = []

    async def candidates(self) -> list[FakeProvider]:
        return self.providers

    async def bind_or_refresh(self, provider: FakeProvider, role: str | None = None) -> BoundModel:
        self.bound.append(provider.key)
        model = SimpleNamespace(copilot_wiring=None)
        return BoundModel(provider.key, f"{provider.key}-model", "default", model)  # type: ignore[arg-type]


def content(text: str) -> Any:
    return SimpleNamespace(event="RunContent", content=text)


def completed(total: int = 9) -> Any:
    metrics = SimpleNamespace(
        input_tokens=5, output_tokens=4, total_tokens=total, reasoning_tokens=0
    )
    return SimpleNamespace(event="RunCompleted", content=None, metrics=metrics)


class FakeAgent:
    """Plays a list of events (or calls a factory per run) like Agent.arun."""

    def __init__(self, script: Any) -> None:
        self.script = script
        self.runs: list[dict[str, Any]] = []

    def arun(self, text: str, **kwargs: Any) -> AsyncIterator[Any]:
        self.runs.append({"text": text, **kwargs})
        return self.script(len(self.runs))


@pytest.fixture
def setup(db: Session, session_factory: sessionmaker[Session]) -> SimpleNamespace:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    chat = chat_repo.create_session(db, user.id)
    return SimpleNamespace(user_id=user.id, session_id=chat.id, factory=session_factory)


def make_runner(setup: SimpleNamespace, providers: list[str]) -> tuple[ChatRunner, FakeRegistry]:
    registry = FakeRegistry([FakeProvider(p) for p in providers])
    deps = RunnerDeps(
        session_factory=setup.factory,
        llm_service=SimpleNamespace(registry=registry),
        ohlcv=FakeOhlcv(BARS),
        settings_service=SettingsService(),
        data_dir=None,
        gateway=FakeGateway(),
        clock=lambda: after_last(BARS),
    )
    return ChatRunner(deps), registry


def request(setup: SimpleNamespace) -> TurnRequest:
    return TurnRequest(
        user_id=setup.user_id,
        session_id=setup.session_id,
        text="hello",
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="D",
    )


async def play(
    chat_runner: ChatRunner, setup: SimpleNamespace, *, during: Any = None
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    registry = TurnRegistry()
    turn = registry.begin(setup.session_id)

    async def emit(name: str, data: dict[str, Any]) -> None:
        events.append((name, data))
        if during is not None:
            await during(name, registry, turn)

    turn.task = asyncio.create_task(chat_runner.run(turn, request(setup), emit))
    await turn.task
    return events


def message(setup: SimpleNamespace, message_id: str) -> ChatMessage:
    with setup.factory() as db:
        row = db.get(ChatMessage, message_id)
        assert row is not None
        db.expunge(row)
        return row


def test_simple_turn_completes(setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def script(_n: int) -> AsyncIterator[Any]:
        yield content("Hi ")
        yield content("there.")
        yield completed()

    agent = FakeAgent(script)
    monkeypatch.setattr(analyst, "build_agent", lambda **_kw: agent)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    events = asyncio.run(play(chat_runner, setup))
    assert [n for n, _ in events] == ["start", "delta", "delta", "done"]
    done = events[-1][1]
    assert done["status"] == "complete" and done["usage"]["total_tokens"] == 9
    assert agent.runs[0]["stream"] is True and agent.runs[0]["user_id"] == analyst.AGNO_USER_ID
    assert agent.runs[0]["session_id"] == setup.session_id
    row = message(setup, done["message_id"])
    assert row.content == "Hi there." and row.status == "complete"


def test_stop_mid_stream_keeps_the_partial_answer(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script(_n: int) -> AsyncIterator[Any]:
        yield content("Partial")
        for _ in range(500):
            await asyncio.sleep(0.01)
            yield content(".")

    monkeypatch.setattr(analyst, "build_agent", lambda **_kw: FakeAgent(script))
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])

    async def stop_after_first_delta(name: str, registry: TurnRegistry, turn: Any) -> None:
        if name == "delta" and not turn.stop.is_set():
            await registry.stop(setup.session_id)

    events = asyncio.run(play(chat_runner, setup, during=stop_after_first_delta))
    names = [n for n, _ in events]
    assert names[-1] == "done" and events[-1][1]["status"] == "stopped"
    assert names.count("delta") <= 2
    row = message(setup, events[-1][1]["message_id"])
    assert row.status == "stopped" and row.content.startswith("Partial")


def test_stop_backstop_cancels_a_silent_stream(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script(_n: int) -> AsyncIterator[Any]:
        yield content("Thinking")
        await asyncio.sleep(60)  # a model that goes quiet
        yield content("never")

    monkeypatch.setattr(analyst, "build_agent", lambda **_kw: FakeAgent(script))
    monkeypatch.setattr(runner, "STOP_GRACE_SECONDS", 0.05)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])

    async def stop_once(name: str, registry: TurnRegistry, turn: Any) -> None:
        if name == "delta" and not turn.stop.is_set():
            await registry.stop(setup.session_id)

    events = asyncio.run(play(chat_runner, setup, during=stop_once))
    assert events[-1][0] == "done" and events[-1][1]["status"] == "stopped"
    row = message(setup, events[-1][1]["message_id"])
    assert row.status == "stopped"


def test_run_error_event_is_an_error(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script(_n: int) -> AsyncIterator[Any]:
        yield SimpleNamespace(event="RunError", content="upstream exploded", error_type=None)

    monkeypatch.setattr(analyst, "build_agent", lambda **_kw: FakeAgent(script))
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    events = asyncio.run(play(chat_runner, setup))
    assert [n for n, _ in events] == ["start", "error"]
    error = events[-1][1]
    assert error["code"] == sse.MODEL_ERROR and "upstream exploded" in error["text"]
    row = message(setup, error["message_id"])
    assert row.status == "error" and row.error["code"] == sse.MODEL_ERROR


def test_auth_refusal_falls_back_to_the_next_provider(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script(n: int) -> AsyncIterator[Any]:
        if n == 1:
            raise ProviderAuthError("refused")
        yield content("From the key.")
        yield completed()

    agent = FakeAgent(script)  # shared, so the second attempt is run 2
    monkeypatch.setattr(analyst, "build_agent", lambda **_kw: agent)
    chat_runner, registry = make_runner(setup, ["chatgpt_plan", "openai_key"])
    events = asyncio.run(play(chat_runner, setup))
    names = [n for n, _ in events]
    assert names == ["start", "warning", "start", "delta", "done"]
    assert events[1][1]["code"] == sse.PROVIDER_FALLBACK
    assert events[2][1]["model"]["provider"] == "openai_key"
    assert registry.bound == ["chatgpt_plan", "openai_key"]
    row = message(setup, events[-1][1]["message_id"])
    assert row.model_provider == "openai_key"


def test_no_provider_is_not_signed_in(setup: SimpleNamespace) -> None:
    chat_runner, _ = make_runner(setup, [])
    events = asyncio.run(play(chat_runner, setup))
    assert [n for n, _ in events] == ["error"]
    assert events[0][1]["code"] == sse.NOT_SIGNED_IN


def test_registry_refuses_a_second_turn() -> None:
    registry = TurnRegistry()
    registry.begin("s1")
    with pytest.raises(runner.TurnBusyError):
        registry.begin("s1")


def test_helpers() -> None:
    summary = runner.args_summary(
        {"symbol": "RELIANCE", "items": [1, 2], "spec": {"a": 1}, "x": None}
    )
    assert summary == "symbol=RELIANCE, items=[2 items], spec={...}"
    assert len(runner.args_summary({"q": "x" * 500, "r": "y" * 500})) <= runner.MAX_ARGS_SUMMARY
    parsed = runner.parse_tool_result(
        '{"result_id": "tr_3", "ok": false, "error": {"message": "bad"}}'
    )
    assert parsed == {"result_id": "tr_3", "ok": False, "summary": "bad"}
    assert runner.parse_tool_result("not json")["ok"] is False
    assert runner.usage_of(None) is None


# Review regressions.


def tool_started(call_id: str, name: str, args: dict[str, Any] | None = None) -> Any:
    tool = SimpleNamespace(tool_call_id=call_id, tool_name=name, tool_args=args or {})
    return SimpleNamespace(event="ToolCallStarted", tool=tool)


def tool_completed(call_id: str, name: str, result: str) -> Any:
    tool = SimpleNamespace(
        tool_call_id=call_id, tool_name=name, tool_args={}, result=result, tool_call_error=False
    )
    return SimpleNamespace(event="ToolCallCompleted", tool=tool)


class ToolAgent(FakeAgent):
    """A FakeAgent whose script gets the turn's real bound tools."""

    def __init__(self, script: Any) -> None:
        super().__init__(script)
        self.tools: dict[str, Any] = {}

    def arun(self, text: str, **kwargs: Any) -> AsyncIterator[Any]:
        self.runs.append({"text": text, **kwargs})
        return self.script(self)


def tool_agent(monkeypatch: pytest.MonkeyPatch, script: Any) -> ToolAgent:
    agent = ToolAgent(script)

    def build(**kw: Any) -> ToolAgent:
        agent.tools = {t.__name__: t for t in kw["tools"]}
        return agent

    monkeypatch.setattr(analyst, "build_agent", build)
    return agent


BRIEF = (
    "## Facts\n- Close is on the chart [tr_1]\n\n## Interpretation\nSideways.\n"
    "Confidence: moderate\n"
)


def test_text_before_a_tool_call_keeps_the_facts(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script(agent: ToolAgent) -> AsyncIterator[Any]:
        yield content("Let me pull the chart state first.")
        yield tool_started("c1", "get_chart_state")
        result = await agent.tools["get_chart_state"]()
        yield tool_completed("c1", "get_chart_state", result)
        yield content(BRIEF)
        yield completed()

    tool_agent(monkeypatch, script)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    events = asyncio.run(play(chat_runner, setup))
    deltas = "".join(d["text"] for n, d in events if n == "delta")
    assert "first.\n\n## Facts" in deltas
    done = events[-1][1]
    assert done["status"] == "complete" and done["confidence"] == "medium"
    row = message(setup, done["message_id"])
    assert row.content == deltas
    assert row.facts == [
        {"text": "Close is on the chart [tr_1]", "result_ids": ["tr_1"], "verified": True}
    ]
    assert row.confidence == "medium"


def test_backstop_cancel_keeps_the_partial_answer_and_its_trace(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.models import ModelUse

    bar = BARS[-5]
    drawing = {
        "tool": "hline",
        "semantic": "support",
        "points": [{"time": bar["time"], "price": bar["low"]}],
    }

    async def script(agent: ToolAgent) -> AsyncIterator[Any]:
        yield content("Reading the chart. ")
        yield tool_started("c1", "get_chart_state")
        state = await agent.tools["get_chart_state"]()
        yield tool_completed("c1", "get_chart_state", state)
        yield tool_started("c2", "draw_annotations")
        drawn = await agent.tools["draw_annotations"](annotations=[drawing])
        yield tool_completed("c2", "draw_annotations", drawn)
        yield content("Now a slow tool...")
        await asyncio.sleep(60)  # a slow tool or a silent model: only the backstop ends it
        yield content("never")

    tool_agent(monkeypatch, script)
    monkeypatch.setattr(runner, "STOP_GRACE_SECONDS", 0.05)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])

    async def play_and_stop_on_slow_text() -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        registry = TurnRegistry()
        turn = registry.begin(setup.session_id)

        async def emit(name: str, data: dict[str, Any]) -> None:
            events.append((name, data))
            # Stop as the stream goes quiet: no further event comes, so only
            # the cancel backstop can end the turn.
            if name == "delta" and "slow" in str(data.get("text")) and not turn.stop.is_set():
                await registry.stop(setup.session_id)

        turn.task = asyncio.create_task(chat_runner.run(turn, request(setup), emit))
        await turn.task
        return events

    events = asyncio.run(play_and_stop_on_slow_text())
    done = events[-1]
    assert done[0] == "done" and done[1]["status"] == "stopped"
    row = message(setup, done[1]["message_id"])
    assert row.status == "stopped"
    assert row.content == "Reading the chart. \n\nNow a slow tool..."
    assert row.model_provider == "chatgpt_plan" and row.model_slug == "chatgpt_plan-model"
    assert row.run_id
    assert [c["name"] for c in row.tool_calls] == ["get_chart_state", "draw_annotations"]
    assert len(row.annotations["created"]) == 1
    assert row.chart_state_version is not None and row.context_trace is not None
    with setup.factory() as db:
        from app.db.models import Annotation

        created = db.get(Annotation, row.annotations["created"][0])
        assert created is not None and created.source["run_id"] == row.run_id
        uses = db.query(ModelUse).filter(ModelUse.output_id == row.id).all()
        assert len(uses) == 1 and uses[0].slug == "chatgpt_plan-model"
    # The side event of the draw reached the browser before done.
    assert "annotations" in [n for n, _ in events]


def test_tool_calls_past_the_budget_end_the_run(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled: list[str] = []

    async def fake_cancel(run_id: str) -> None:
        cancelled.append(run_id)

    async def script(agent: ToolAgent) -> AsyncIterator[Any]:
        for i in range(50):  # a model that keeps asking for refused tools
            yield tool_started(f"c{i}", "get_chart_state")
            result = await agent.tools["get_chart_state"]()
            yield tool_completed(f"c{i}", "get_chart_state", result)
        yield content("never reached")

    tool_agent(monkeypatch, script)
    monkeypatch.setattr(runner, "_cancel_run", fake_cancel)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    chat_runner.deps.limits = runner.TurnLimits(max_tool_calls=3, tool_call_grace=2)
    events = asyncio.run(play(chat_runner, setup))
    starts = [d for n, d in events if n == "tool_start"]
    assert len(starts) == 5  # the budget plus the grace, then the run is cancelled
    warning = next(d for n, d in events if n == "warning")
    assert warning["code"] == sse.TOOL_LIMIT and warning["reason"] == "tool_calls"
    assert events[-1][0] == "done" and events[-1][1]["status"] == "stopped"
    assert len(cancelled) == 1


def test_model_requests_and_the_deadline_bound_a_turn(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_cancel_run", lambda _run_id: asyncio.sleep(0))

    async def chatty(_agent: ToolAgent) -> AsyncIterator[Any]:
        for _ in range(20):
            yield SimpleNamespace(event="ModelRequestStarted")
            yield content(".")

    tool_agent(monkeypatch, chatty)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    chat_runner.deps.limits = runner.TurnLimits(max_model_requests=4)
    events = asyncio.run(play(chat_runner, setup))
    warning = next(d for n, d in events if n == "warning")
    assert warning["reason"] == "model_requests"
    assert sum(1 for n, _ in events if n == "delta") == 4

    async def slow(_agent: ToolAgent) -> AsyncIterator[Any]:
        yield content("Working")
        await asyncio.sleep(60)
        yield content("never")

    tool_agent(monkeypatch, slow)
    chat_runner, _ = make_runner(setup, ["chatgpt_plan"])
    chat_runner.deps.limits = runner.TurnLimits(max_turn_seconds=0.1)
    events = asyncio.run(play(chat_runner, setup))
    warning = next(d for n, d in events if n == "warning")
    assert warning["reason"] == "deadline"
    done = events[-1][1]
    assert done["status"] == "stopped"
    assert message(setup, done["message_id"]).content == "Working"
