"""A Skill-builder run end to end: the build route, the chat route, replay, persistence.

The model is the scripted fake Responses server (nothing leaves the
process). The scripted run lists lessons, reads one, lists the existing
skills, drafts a skill whose balance_min_bars is too strict, replays it
(0 percent: no zone is found), proposes an edit with the parameter lowered,
replays again (100 percent, with the first version's rate as the previous
one), and proposes an edit to an existing skill. Replay reads the bars from
the OHLCV cache: the fake OpenAlgo must see no history call.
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
from app.db.models.skill import Skill, SkillBuilderRun, SkillTestRun, SkillVersion
from app.main import create_app
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.service import LlmService
from app.services.skills import builder_runs, service
from app.services.skills.builder_runs import GATE, NOTHING_SUMMARY
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fakes.fake_responses import FakeResponses, Reply, StaticCredential, text
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.replay_fixtures import (
    DAY,
    Correction,
    balance_series,
    bar_time,
    make_lesson,
    store_bars,
    zone,
)

PLAN_TOKEN = "fake-plan-token-skill-builder"  # made up for tests
SUMMARY = "I drafted one skill, tuned it to a 100% replay pass rate and refined another."
NEW_NAME = "balance-range-zones"
EXPLANATION = "I mark a balance zone where price stays inside the range for many bars."
BARS = balance_series()
AS_OF = BARS[-1]["time"] + DAY


class Harness:
    def __init__(self, logged: LoggedIn, fake: FakeResponses, openalgo: FakeOpenAlgo) -> None:
        self.logged = logged
        self.fake = fake
        self.openalgo = openalgo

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

    def setup_learnings(self) -> tuple[list[str], str]:
        """Cached bars, two lessons whose final zone is the range, and an existing skill."""
        with self.db() as db:
            store_bars(db, BARS)
            user_id = self.logged.user.id
            final = zone(bar_time(35), bar_time(53), 110.0, 100.0)
            proposal = zone(bar_time(10), bar_time(20), 95.0, 80.0)
            ids = [
                make_lesson(
                    db,
                    user_id,
                    [Correction("edit", proposal, final)],
                    as_of=AS_OF,
                    explanation=EXPLANATION,
                    created_index=n,
                )
                for n in (1, 2)
            ]
            existing = service.create_draft(
                db,
                {
                    "name": "daily-swing-levels",
                    "title": "Daily swing levels",
                    "description": "Mark the daily swing highs and lows as levels.",
                    "triggers": {"timeframes": ["D"], "task_tags": ["swing"]},
                    "steps": ["Run detect_swings on the daily chart", "Draw the last levels"],
                    "tool_params": {"pivot_left": 3, "pivot_right": 3},
                    "allowed_tools": ["detect_swings"],
                },
                user_id=user_id,
                source="user_edit",
            )
            return ids, existing.skill_id


@pytest.fixture
def harness(settings: Settings, db_path: Any) -> Iterator[Harness]:
    app = create_app(settings)
    openalgo = FakeOpenAlgo()
    install_fakes(app, openalgo)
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
        yield Harness(LoggedIn(client=client, user=user, csrf=csrf), fake, openalgo)
    assert GATE.current() is None


def _call(tool: str, /, **arguments: Any) -> Reply:
    return Reply(function_calls=[(tool, arguments)])


def _spec(min_bars: int) -> dict[str, Any]:
    return {
        "name": NEW_NAME,
        "title": "Balance range zones",
        "description": "Mark daily balance zones where price stays inside a narrow range.",
        "triggers": {"timeframes": ["D"], "task_tags": ["balance_zone"]},
        "steps": [
            "Run detect_balance_zones on the daily chart",
            "Keep the zones that last long enough and touch both edges",
        ],
        "tool_params": {"balance_min_bars": min_bars},
        "allowed_tools": ["detect_balance_zones"],
    }


def script_full_run(harness: Harness, ids: list[str], existing_id: str) -> None:
    """The scripted run of the module docstring.

    Ids the model reads from earlier tool results (the new skill and its
    versions) are looked up when the fake answers, as a model would read
    them from the tool output.
    """
    evidence = [
        {"lesson_id": ids[0], "quote": "price stays inside the range for many bars"},
        {"lesson_id": ids[1], "quote": "I mark a balance zone"},
    ]

    def newest(version: int) -> SkillVersion:
        with harness.db() as db:
            skill = db.scalar(select(Skill).where(Skill.name == NEW_NAME))
            assert skill is not None
            row = service.get_version(db, skill.id, version)
            db.expunge(row)
            return row

    def replay_v(version: int):
        return lambda _body: _call("run_replay", skill_version_id=newest(version).id)

    def edit_new(_body: Any) -> Reply:
        spec = _spec(8)
        spec.pop("name")
        return _call(
            "propose_skill_edit",
            skill_id=newest(1).skill_id,
            spec=spec,
            change_summary="Lower balance_min_bars to 8: the strict value found no zone.",
            evidence=evidence,
        )

    edit_existing_spec = {
        "title": "Daily swing levels",
        "description": "Mark the daily swing highs and lows as levels, with wider pivots.",
        "triggers": {"timeframes": ["D"], "task_tags": ["swing"]},
        "steps": ["Run detect_swings on the daily chart", "Draw the last levels"],
        "tool_params": {"pivot_left": 4, "pivot_right": 4},
        "allowed_tools": ["detect_swings"],
    }
    harness.fake.queue(
        _call("list_lessons", limit=20),
        _call("get_lesson", lesson_id=ids[0]),
        _call("list_skills"),
        _call("draft_skill", spec=_spec(40), evidence=evidence),
        replay_v(1),
        edit_new,
        replay_v(2),
        _call(
            "propose_skill_edit",
            skill_id=existing_id,
            spec=edit_existing_spec,
            change_summary="Wider pivots, as the lessons mark only the larger swings.",
            evidence=[{"lesson_id": ids[0], "quote": "I mark a balance zone"}],
        ),
        text(SUMMARY),
    )


def _assert_full_run(
    harness: Harness, events: list[tuple[str, dict[str, Any]]], existing_id: str
) -> str:
    names = [name for name, _ in events]
    assert names[0] == "start" and names[-1] == "done"
    tool_starts = [d["name"] for n, d in events if n == "tool_start"]
    assert tool_starts == [
        "list_lessons",
        "get_lesson",
        "list_skills",
        "draft_skill",
        "run_replay",
        "propose_skill_edit",
        "run_replay",
        "propose_skill_edit",
    ]
    ends = [d for n, d in events if n == "tool_end"]
    assert all(d["ok"] for d in ends), ends
    drafts = [d for n, d in events if n == "draft"]
    assert [(d["version"], d["kind"]) for d in drafts] == [(1, "new"), (2, "edit"), (2, "edit")]
    assert drafts[2]["skill_id"] == existing_id
    replays = [d for n, d in events if n == "replay"]
    assert [r["pass_rate"] for r in replays] == [0.0, 1.0]
    # v1 was the run's own intermediate draft (never approved), so v2 has no baseline.
    assert replays[1]["previous_pass_rate"] is None
    assert replays[1]["version"] == 2
    done = events[-1][1]
    assert done["status"] == "complete"
    assert done["summary"] == SUMMARY
    assert len(done["drafts"]) == 3 and len(done["replays"]) == 2

    # What reached the model: Skill-builder instructions and only its tools.
    first = harness.fake.bodies()[0]
    assert "You are the Skill-builder agent" in str(first.get("instructions", ""))
    sent_tools = {t.get("name") for t in first.get("tools", [])}
    assert sent_tools == {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "list_skills",
        "get_skill",
        "list_skill_drafts",
        "draft_skill",
        "propose_skill_edit",
        "run_replay",
    }

    run_id = done["run_id"]
    with harness.db() as db:
        run = db.get(SkillBuilderRun, run_id)
        assert run is not None and run.status == "complete"
        assert run.summary == SUMMARY
        assert run.model_provider == "chatgpt_plan" and run.model_slug
        assert run.usage and run.usage["total_tokens"] > 0
        versions = db.scalars(
            select(SkillVersion).where(SkillVersion.builder_run_id == run_id)
        ).all()
        assert len(versions) == 3
        # Nothing is active: every version the run wrote is a draft or under test,
        # except the intermediate v1 the same run replaced with v2.
        assert {v.status for v in versions} <= {"draft", "testing", "rejected"}
        new_skill = db.scalar(select(Skill).where(Skill.name == NEW_NAME))
        assert new_skill is not None and new_skill.current_version is None
        v1 = service.get_version(db, new_skill.id, 1)
        v2 = service.get_version(db, new_skill.id, 2)
        assert v1.tool_params == {"balance_min_bars": 40}
        assert v2.tool_params == {"balance_min_bars": 8}
        assert v2.change_summary.startswith("Lower balance_min_bars")
        assert v1.status == "rejected" and v2.status == "testing"
        assert v1.decision_reason == "replaced by v2 in the same builder run"
        runs = db.scalars(select(SkillTestRun).order_by(SkillTestRun.started_at)).all()
        assert [(r.skill_version_id, r.pass_rate) for r in runs] == [(v1.id, 0.0), (v2.id, 1.0)]
        assert runs[1].previous_pass_rate is None
        assert [e.kind for e in service.examples_of(db, v1.id)] == ["lesson", "lesson"]
        existing = service.get_version(db, existing_id, 2)
        assert existing.tool_params == {"pivot_left": 4, "pivot_right": 4}
        use = db.scalar(select(ModelUse).where(ModelUse.output_id == run_id))
        assert use is not None and use.output_kind == "skill_builder_run"
    # Replay never asked OpenAlgo for bars: they were cached.
    assert harness.openalgo.history_calls == []
    return run_id


def test_build_route_streams_drafts_and_replays(harness: Harness) -> None:
    ids, existing_id = harness.setup_learnings()
    script_full_run(harness, ids, existing_id)
    response = harness.post("/api/skills/build", {})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    run_id = _assert_full_run(harness, sse.parse_stream(response.text), existing_id)
    with harness.db() as db:
        assert db.get(SkillBuilderRun, run_id).trigger == "button"
    listed = harness.client.get("/api/skills/build/runs").json()
    assert listed["active"] is None and listed["runs"][0]["id"] == run_id
    assert len(listed["runs"][0]["drafts"]) == 3
    assert harness.client.get(f"/api/skills/build/runs/{run_id}").json()["status"] == "complete"
    assert harness.client.get("/api/skills/build/runs/nope").status_code == 404


def test_chat_request_is_routed_to_the_skill_builder(harness: Harness) -> None:
    ids, existing_id = harness.setup_learnings()
    script_full_run(harness, ids, existing_id)
    session_id = harness.post("/api/chat/sessions").json()["id"]
    response = harness.post(
        f"/api/chat/{session_id}/messages",
        {
            "text": "Build skills from your recent learnings",
            "chart": {"symbol": "RELIANCE", "exchange": "NSE"},
        },
    )
    assert response.status_code == 200, response.text
    events = sse.parse_stream(response.text)
    assert events[0][0] == "start" and events[0][1]["route"] == "skill_builder"
    run_id = _assert_full_run(harness, events, existing_id)
    done = events[-1][1]
    assert done["route"] == "skill_builder" and done["run_id"] == run_id
    with harness.db() as db:
        assert db.get(SkillBuilderRun, run_id).trigger == "chat"
        answer = db.get(ChatMessage, done["message_id"])
        assert answer.status == "complete"
        assert answer.content.startswith(SUMMARY)
        assert "- New skill: Balance range zones v1 (replay pass rate 0%)" in answer.content
        assert "Balance range zones v2 (replay pass rate 100%)" in answer.content
        assert answer.context_trace == {"route": "skill_builder", "skill_builder_run_id": run_id}


def test_test_route_replays_a_version(harness: Harness) -> None:
    _, existing_id = harness.setup_learnings()
    with harness.db() as db:
        draft = service.create_draft(
            db, _spec(8), user_id=harness.logged.user.id, source="user_edit"
        )
        skill_id = draft.skill_id
    response = harness.post(f"/api/skills/{skill_id}/versions/1/test")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "finished" and body["pass_rate"] == 1.0
    assert body["lessons_matched"] == 2 and body["lessons_passed"] == 2
    assert body["results"][0]["status"] == "passed"
    # The swing skill has no swing lessons to replay: no pass rate, but a finished run.
    other = harness.post(f"/api/skills/{existing_id}/versions/1/test").json()
    assert other["status"] == "finished" and other["pass_rate"] is None
    assert harness.post(f"/api/skills/{skill_id}/versions/9/test").status_code == 404
    assert harness.post("/api/skills/bad id!/versions/1/test").status_code == 404
    assert harness.openalgo.history_calls == []
    # The approval gate of the core service now sees a finished run.
    with harness.db() as db:
        assert service.latest_finished_run(db, draft.id) is not None


def test_background_run_can_be_polled(harness: Harness) -> None:
    ids, existing_id = harness.setup_learnings()
    script_full_run(harness, ids, existing_id)
    response = harness.post("/api/skills/build", {"stream": False})
    assert response.status_code == 202, response.text
    body = response.json()
    deadline = time.monotonic() + 20
    run: dict[str, Any] = {}
    while time.monotonic() < deadline:
        run = harness.client.get(body["poll"]).json()
        if run["status"] != "running":
            break
        time.sleep(0.05)
    assert run["status"] == "complete"
    assert len(run["drafts"]) == 3


def test_one_run_at_a_time(harness: Harness) -> None:
    harness.setup_learnings()
    held = GATE.begin("held-by-test")
    try:
        response = harness.post("/api/skills/build", {})
        assert response.status_code == 409 and response.json()["error_type"] == "busy"
        session_id = harness.post("/api/chat/sessions").json()["id"]
        chat = harness.post(
            f"/api/chat/{session_id}/messages",
            {"text": "build skills", "chart": {"symbol": "TCS", "exchange": "NSE"}},
        )
        events = sse.parse_stream(chat.text)
        assert events[-1][0] == "error" and events[-1][1]["code"] == "busy"
    finally:
        GATE.end(held)
    assert harness.fake.bodies() == []


def test_nothing_to_build_from_means_no_model_request(harness: Harness) -> None:
    response = harness.post("/api/skills/build", {})
    events = sse.parse_stream(response.text)
    assert [n for n, _ in events] == ["start", "done"]
    assert events[-1][1]["summary"] == NOTHING_SUMMARY
    assert harness.fake.bodies() == []


def test_a_model_failure_is_stored_as_an_error(harness: Harness) -> None:
    harness.setup_learnings()
    from tests.fakes.fake_responses import error

    harness.fake.queue(error(400, "model_not_supported", "This model is not available."))
    events = sse.parse_stream(harness.post("/api/skills/build", {}).text)
    assert events[-1][0] == "error"
    assert events[-1][1]["detail"] == events[-1][1]["text"]
    with harness.db() as db:
        run = db.get(SkillBuilderRun, events[-1][1]["run_id"])
        assert run.status == "error" and run.error and run.finished_at is not None


def test_build_and_test_need_login_and_csrf(harness: Harness, make_client: Any) -> None:
    assert harness.client.post("/api/skills/build", json={}).status_code == 403
    assert harness.client.post("/api/skills/x/versions/1/test", json={}).status_code == 403
    anonymous = make_client(harness.app)
    assert anonymous.get("/api/skills/build/runs").status_code in (302, 303, 401)
    assert harness.post("/api/skills/build", {"stream": "maybe"}).status_code == 400


def test_interrupted_runs_are_swept(harness: Harness) -> None:
    with harness.db() as db:
        db.add(SkillBuilderRun(id="stale-run", trigger="button", status="running"))
        db.commit()
        assert builder_runs.sweep_interrupted(db) == 1
        row = db.get(SkillBuilderRun, "stale-run")
        assert row.status == "error" and row.error["code"] == "interrupted"


def test_stop_without_a_run(harness: Harness) -> None:
    response = harness.post("/api/skills/build/runs/not-running/stop")
    assert response.status_code == 200 and response.json() == {"stopped": False}


def test_replay_tolerance_setting(harness: Harness) -> None:
    client = harness.client
    assert client.get("/api/skills/replay-tolerance").json() == {
        "price_atr": 0.5,
        "time_bars": 2,
        "defaults": {"price_atr": 0.5, "time_bars": 2},
    }
    headers = {"X-CSRF-Token": harness.logged.csrf}
    assert client.put("/api/skills/replay-tolerance", json={"price_atr": 1}).status_code == 403
    saved = client.put(
        "/api/skills/replay-tolerance", json={"price_atr": 1.0, "time_bars": 3}, headers=headers
    )
    assert saved.status_code == 200 and saved.json()["price_atr"] == 1.0
    for bad in ({"price_atr": 0}, {"price_atr": 9}, {"time_bars": 1.5}, {"x": 1}):
        refused = client.put("/api/skills/replay-tolerance", json=bad, headers=headers)
        assert refused.status_code == 422, bad
    # A replay now judges with the saved tolerance and records it on the run.
    harness.setup_learnings()
    with harness.db() as db:
        draft = service.create_draft(
            db, _spec(8), user_id=harness.logged.user.id, source="user_edit"
        )
    body = harness.post(f"/api/skills/{draft.skill_id}/versions/1/test").json()
    assert body["tolerance"]["price_atr"] == 1.0 and body["tolerance"]["time_bars"] == 3


def test_a_plan_usage_limit_gets_the_app_sentence_and_the_settings_badge(
    harness: Harness,
) -> None:
    """Acceptance fix D26: never the upstream developer text, and never "Ready"."""
    harness.setup_learnings()
    from app.services.llm.errors import PLAN_LIMIT_SENTENCE
    from tests.fakes.fake_responses import plan_limit

    harness.fake.queue(plan_limit(resets_in_seconds=3600))
    events = sse.parse_stream(harness.post("/api/skills/build", {}).text)
    name, body = events[-1]
    assert name == "error"
    assert body["code"] == "plan_error"
    assert PLAN_LIMIT_SENTENCE in body["text"] and "Ask the user" not in body["text"]
    assert "You can try again after" in body["text"]
    with harness.db() as db:
        run = db.get(SkillBuilderRun, body["run_id"])
        assert run.error["code"] == "plan_error"
    page = harness.client.get("/settings/models", headers={"HX-Request": "true"})
    assert "Limit reached" in page.text
