"""A Reflection run end to end: the button route, the chat route, persistence, refusals.

The model is the scripted fake Responses server (nothing leaves the
process). The scripted run lists lessons, reads two, checks existing
knowledge, proposes one memory, one best practice backed by 3 lessons, one
preference change and one skill draft, and tries a best practice with too
little evidence, which the tool refuses. The run is stored with its model,
usage, lesson ids and summary, and every proposal is pending.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents import sse
from app.config import Settings
from app.db.models import ChatMessage, ModelUse
from app.db.models.learning import Proposal, ReflectionRun
from app.main import create_app
from app.services.learning import reflection_runs
from app.services.learning.reflection_runs import GATE, NO_LESSONS_SUMMARY
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.service import LlmService
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fakes.fake_responses import FakeResponses, Reply, StaticCredential, text
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.reflection_fixtures import balance_lessons

PLAN_TOKEN = "fake-plan-token-reflection"  # made up for tests
SUMMARY = "I read 2 of 4 lessons and filed 4 proposals; one best practice lacked evidence."


class Harness:
    def __init__(self, logged: LoggedIn, fake: FakeResponses) -> None:
        self.logged = logged
        self.fake = fake

    @property
    def client(self) -> TestClient:
        return self.logged.client

    @property
    def app(self) -> FastAPI:
        return self.client.app  # type: ignore[return-value]

    def db(self) -> Any:
        return self.app.state.session_factory()

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self.client.post(path, json=body or {}, headers={"X-CSRF-Token": self.logged.csrf})

    def lessons(self) -> list[str]:
        with self.db() as db:
            return balance_lessons(db, self.logged.user.id)


@pytest.fixture
def harness(settings: Settings, db_path: Any) -> Iterator[Harness]:
    app = create_app(settings)
    install_fakes(app, FakeOpenAlgo())
    fake = FakeResponses()
    credential = StaticCredential(PLAN_TOKEN)
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        app.state.llm_service = LlmService(
            app.state.session_factory,
            app.state.secrets_service,
            providers=[
                ChatGptPlanProvider(credential=credential, async_inner=fake.async_transport()),
                OpenAIKeyProvider(
                    app.state.session_factory,
                    app.state.secrets_service,
                    async_inner=fake.async_transport(),
                ),
            ],
        )
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
        csrf = login_as(client, user.id)
        refreshed = client.post(
            "/settings/models/refresh", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}
        )
        assert refreshed.status_code == 200
        yield Harness(LoggedIn(client=client, user=user, csrf=csrf), fake)
    assert GATE.current() is None


def _call(tool: str, /, **arguments: Any) -> Reply:
    # fake_responses.tool_call takes the tool as ``name``, which propose_skill_draft
    # also has as an argument.
    return Reply(function_calls=[(tool, arguments)])


def _calls(*calls: tuple[str, dict[str, Any]]) -> Reply:
    return Reply(function_calls=list(calls))


def script_full_run(fake: FakeResponses, ids: list[str]) -> None:
    """The scripted Reflection run of the module docstring."""
    fake.queue(
        _call("list_lessons", limit=20),
        _calls(("get_lesson", {"lesson_id": ids[0]}), ("get_lesson", {"lesson_id": ids[1]})),
        _call("list_existing_knowledge"),
        _call(
            "propose_memory",
            title="Uses 20/50 EMA on daily",
            memory="The user always uses the 20 and 50 EMA on the daily chart.",
            topics=["indicators", "ema"],
            evidence=[{"lesson_id": ids[3], "quote": "20 and 50 EMA on the daily chart"}],
            rationale="Stated directly in a Teach mode note.",
            confidence="high",
            scope={"timeframes": ["D"]},
        ),
        _call(
            "propose_best_practice",
            title="Weekly balance zones",
            body="A weekly balance zone needs repeated touches on both edges.",
            rules=[
                "Mark a balance zone only after at least 3 touches on both edges on the "
                "weekly chart."
            ],
            evidence=[
                {"lesson_id": ids[0], "quote": "at least 3 touches on both edges"},
                {"lesson_id": ids[1], "quote": "Three touches on the top and the bottom"},
                {"lesson_id": ids[2], "quote": "only two touches on the lower edge"},
            ],
            rationale="Three lessons repeat the same touch rule.",
            confidence="high",
            scope={"timeframes": ["W"], "task_tags": ["balance_zone"]},
        ),
        _call(
            "propose_preference_change",
            title="Balance zones need 3 touches",
            changes={"balance_min_touches": 3},
            evidence=[
                {"lesson_id": ids[0], "quote": "at least 3 touches"},
                {"lesson_id": ids[1]},
            ],
            rationale="The user keeps asking for 3 touches.",
            confidence="medium",
        ),
        _call(
            "propose_skill_draft",
            title="Weekly balance procedure",
            name="weekly-balance-zones",
            description="Find weekly balance zones the way the user marks them.",
            steps=[
                {"action": "Find confirmed swings on the weekly chart", "tool": "detect_swings"},
                {
                    "action": "Keep balance zones with 3 touches on both edges",
                    "tool": "detect_balance_zones",
                    "params": {"balance_min_touches": 3},
                },
            ],
            parameters={"min_touches": 3},
            timeframes=["W"],
            evidence=[{"lesson_id": ids[0]}, {"lesson_id": ids[1]}],
            rationale="The same two steps appear in the lessons.",
            confidence="low",
        ),
        _call(
            "propose_best_practice",
            title="Daily EMA stack",
            body="Use the 20 and 50 EMA on daily charts.",
            rules=["Always add the 20 and 50 EMA on the daily chart."],
            evidence=[{"lesson_id": ids[3], "quote": "20 and 50 EMA"}],
            rationale="One lesson.",
        ),
        text(SUMMARY),
    )


def _assert_full_run(harness: Harness, events: list[tuple[str, dict[str, Any]]], ids: list[str]):
    names = [name for name, _ in events]
    assert names[0] == "start"
    assert names[-1] == "done"
    tool_starts = [d["name"] for n, d in events if n == "tool_start"]
    assert tool_starts == [
        "list_lessons",
        "get_lesson",
        "get_lesson",
        "list_existing_knowledge",
        "propose_memory",
        "propose_best_practice",
        "propose_preference_change",
        "propose_skill_draft",
        "propose_best_practice",
    ]
    ends = [d for n, d in events if n == "tool_end"]
    assert [d["ok"] for d in ends] == [True] * 8 + [False]
    assert ends[-1]["summary"].startswith(
        "refused: a best practice needs evidence from at least 3 lessons"
    )
    proposals = [d for n, d in events if n == "proposal"]
    assert [p["kind"] for p in proposals] == [
        "memory",
        "best_practice",
        "preference",
        "skill_draft",
    ]
    done = events[-1][1]
    assert done["status"] == "complete"
    assert done["summary"] == SUMMARY
    assert [p["id"] for p in done["proposals"]] == [p["id"] for p in proposals]

    # What reached the model: Reflection instructions and only Reflection tools.
    first = harness.fake.bodies()[0]
    assert "You are the Reflection agent" in str(first.get("instructions", ""))
    sent_tools = {t.get("name") for t in first.get("tools", [])}
    assert sent_tools == {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "propose_memory",
        "propose_best_practice",
        "propose_preference_change",
        "propose_skill_draft",
    }

    run_id = done["run_id"]
    with harness.db() as db:
        run = db.get(ReflectionRun, run_id)
        assert run is not None
        assert run.status == "complete"
        assert run.summary == SUMMARY
        assert run.model_provider == "chatgpt_plan"
        assert run.model_slug
        assert run.usage and run.usage["total_tokens"] > 0
        assert run.finished_at is not None
        # Read: ids[0], ids[1]; cited besides: ids[3], ids[2].
        assert set(run.lesson_ids) == set(ids)
        assert run.lesson_ids[:2] == ids[:2]
        rows = db.scalars(select(Proposal).where(Proposal.reflection_run_id == run_id)).all()
        assert sorted(r.kind for r in rows) == [
            "best_practice",
            "memory",
            "preference",
            "skill_draft",
        ]
        assert {r.status for r in rows} == {"pending"}
        assert all(r.model_slug == run.model_slug for r in rows)
        best = next(r for r in rows if r.kind == "best_practice")
        assert best.evidence["count"] == 3
        assert best.scope["timeframes"] == ["W"]
        pref = next(r for r in rows if r.kind == "preference")
        assert pref.content["changes"] == {"balance_min_touches": 3}
        use = db.scalar(select(ModelUse).where(ModelUse.output_id == run_id))
        assert use is not None and use.output_kind == "reflection_run"
    return run_id


def test_button_run_streams_proposals_and_persists(harness: Harness) -> None:
    ids = harness.lessons()
    script_full_run(harness.fake, ids)
    response = harness.post("/api/learning/reflect", {})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse.parse_stream(response.text)
    run_id = _assert_full_run(harness, events, ids)
    with harness.db() as db:
        assert db.get(ReflectionRun, run_id).trigger == "button"

    listed = harness.client.get("/api/learning/runs").json()
    assert listed["active"] is None
    assert listed["runs"][0]["id"] == run_id
    assert len(listed["runs"][0]["proposal_ids"]) == 4
    one = harness.client.get(f"/api/learning/runs/{run_id}").json()
    assert one["status"] == "complete" and len(one["proposals"]) == 4
    assert harness.client.get("/api/learning/runs/nope").status_code == 404


def test_chat_request_is_routed_to_the_reflection_agent(harness: Harness) -> None:
    ids = harness.lessons()
    script_full_run(harness.fake, ids)
    session_id = harness.post("/api/chat/sessions").json()["id"]
    response = harness.post(
        f"/api/chat/{session_id}/messages",
        {"text": "Reflect on what you learned", "chart": {"symbol": "RELIANCE", "exchange": "NSE"}},
    )
    assert response.status_code == 200, response.text
    events = sse.parse_stream(response.text)
    start = events[0][1]
    assert events[0][0] == "start" and start["route"] == "reflection"
    run_id = _assert_full_run(harness, events, ids)
    done = events[-1][1]
    assert done["route"] == "reflection" and done["run_id"] == run_id
    with harness.db() as db:
        run = db.get(ReflectionRun, run_id)
        assert run.trigger == "chat"
        answer = db.get(ChatMessage, done["message_id"])
        assert answer.status == "complete"
        assert answer.content.startswith(SUMMARY)
        assert "- Best practice: Weekly balance zones" in answer.content
        assert answer.context_trace == {"route": "reflection", "reflection_run_id": run_id}
        assert run.message_id == answer.id


def test_ordinary_chat_still_goes_to_the_analyst(harness: Harness) -> None:
    harness.fake.queue(text("Plain answer."))
    session_id = harness.post("/api/chat/sessions").json()["id"]
    response = harness.post(
        f"/api/chat/{session_id}/messages",
        {"text": "What do you see?", "chart": {"symbol": "RELIANCE", "exchange": "NSE"}},
    )
    events = sse.parse_stream(response.text)
    assert "route" not in events[0][1]
    assert "Analyst" in str(harness.fake.bodies()[0].get("instructions", ""))
    with harness.db() as db:
        assert db.scalars(select(ReflectionRun)).all() == []


def test_background_run_can_be_polled(harness: Harness) -> None:
    ids = harness.lessons()
    script_full_run(harness.fake, ids)
    response = harness.post("/api/learning/reflect", {"stream": False})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "running" and body["poll"].endswith(body["run_id"])
    deadline = time.monotonic() + 20
    run: dict[str, Any] = {}
    while time.monotonic() < deadline:
        run = harness.client.get(body["poll"]).json()
        if run["status"] != "running":
            break
        time.sleep(0.05)
    assert run["status"] == "complete"
    assert len(run["proposal_ids"]) == 4


def test_one_run_at_a_time(harness: Harness) -> None:
    harness.lessons()
    held = GATE.begin("held-by-test")
    try:
        response = harness.post("/api/learning/reflect", {})
        assert response.status_code == 409
        assert response.json()["error_type"] == "busy"
        session_id = harness.post("/api/chat/sessions").json()["id"]
        chat = harness.post(
            f"/api/chat/{session_id}/messages",
            {
                "text": "turn your learnings into rules",
                "chart": {"symbol": "TCS", "exchange": "NSE"},
            },
        )
        events = sse.parse_stream(chat.text)
        assert events[-1][0] == "error" and events[-1][1]["code"] == "busy"
    finally:
        GATE.end(held)
    assert harness.fake.bodies() == []


def test_no_lessons_means_no_model_request(harness: Harness) -> None:
    response = harness.post("/api/learning/reflect", {})
    events = sse.parse_stream(response.text)
    assert [n for n, _ in events] == ["start", "done"]
    assert events[-1][1]["summary"] == NO_LESSONS_SUMMARY
    assert harness.fake.bodies() == []


def test_bad_filters_are_refused(harness: Harness) -> None:
    assert harness.post("/api/learning/reflect", {"since": "yesterday"}).status_code == 400
    assert harness.post("/api/learning/reflect", {"stream": "maybe"}).status_code == 400
    assert harness.post("/api/learning/reflect", {"timeframe": "??"}).status_code == 400
    assert GATE.current() is None


def test_a_model_failure_is_stored_as_an_error(harness: Harness) -> None:
    harness.lessons()
    from tests.fakes.fake_responses import error

    harness.fake.queue(error(400, "model_not_supported", "This model is not available."))
    response = harness.post("/api/learning/reflect", {})
    events = sse.parse_stream(response.text)
    assert events[-1][0] == "error"
    run_id = events[-1][1]["run_id"]
    with harness.db() as db:
        run = db.get(ReflectionRun, run_id)
        assert run.status == "error" and run.error and run.finished_at is not None


def test_reflect_needs_login_and_csrf(harness: Harness, make_client: Any) -> None:
    no_csrf = harness.client.post("/api/learning/reflect", json={})
    assert no_csrf.status_code == 403
    anonymous = make_client(harness.app)
    assert anonymous.get("/api/learning/runs").status_code in (302, 303, 401)


def test_interrupted_runs_are_swept(harness: Harness) -> None:
    with harness.db() as db:
        db.add(ReflectionRun(id="stale-run", trigger="button", status="running", lesson_ids=[]))
        db.commit()
        assert reflection_runs.sweep_interrupted(db) == 1
        row = db.get(ReflectionRun, "stale-run")
        assert row.status == "error" and row.error["code"] == "interrupted"


def test_stop_without_a_run(harness: Harness) -> None:
    response = harness.post("/api/learning/runs/not-running/stop")
    assert response.status_code == 200
    assert response.json() == {"stopped": False}


def test_run_gate_allows_one_run_and_stops_it() -> None:
    import asyncio

    gate = reflection_runs.RunGate()
    active = gate.begin("run-1")
    with pytest.raises(reflection_runs.ReflectionBusyError):
        gate.begin("run-2")
    assert asyncio.run(gate.stop("other-run")) is None
    assert asyncio.run(gate.stop("run-1")) is active
    assert active.stop.is_set()
    gate.end(active)
    assert gate.current() is None
    gate.end(gate.begin("run-3"))
