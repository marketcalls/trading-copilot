"""The Skill-builder agent's tools: validation, grounding, bounded drafts and replays, safety.

Tools are called through their bound (Agno-facing) form, so argument
validation and the JSON the model reads are covered too. The skill services
are stubbed (tests/fixtures/skill_builder_fixtures.py).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.agents import safety
from app.agents.tools import skill_builder_tools as sbt
from app.agents.tools.skill_builder_tools import SkillBuilderEnv, build_skill_builder_tools
from tests.fixtures.reflection_fixtures import balance_lessons, make_user
from tests.fixtures.skill_builder_fixtures import (
    EXISTING_ID,
    StubSkills,
    balance_spec,
    make_builder_env,
)


def tools_of(env: SkillBuilderEnv) -> dict[str, Any]:
    return {tool.__name__: tool for tool in build_skill_builder_tools(env)}


def call(env: SkillBuilderEnv, tool: str, /, **kwargs: Any) -> dict[str, Any]:
    body = json.loads(asyncio.run(tools_of(env)[tool](**kwargs)))
    assert isinstance(body, dict)
    return body


def error_text(body: dict[str, Any]) -> str:
    assert body["ok"] is False, body
    return str(body["error"]["message"])


@pytest.fixture
def lessons(db: Session) -> tuple[int, list[str]]:
    user = make_user(db)
    return user.id, balance_lessons(db, user.id)


def evidence(ids: list[str]) -> list[dict[str, str]]:
    return [
        {"lesson_id": ids[0], "quote": "at least 3 touches on both edges"},
        {"lesson_id": ids[1], "quote": "Three touches on the top and the bottom"},
    ]


# Safety.


def test_tool_set_is_the_allow_list() -> None:
    assert set(sbt.tool_names()) == safety.SKILL_BUILDER_TOOLS
    assert len(sbt.tool_names()) == len(safety.SKILL_BUILDER_TOOLS)


def test_allow_list_has_no_chart_order_memory_or_script_tool() -> None:
    names = safety.SKILL_BUILDER_TOOLS
    assert not names & safety.ALLOWED_TOOLS  # nothing of the Analyst's (chart, market, drawing)
    assert not any(safety.looks_like_trading(n) for n in names)
    for word in ("script", "draw", "chart", "memory", "order", "annotation", "ohlcv", "quote"):
        assert not any(word in n for n in names), word
    # No proposal filing either: that is the Reflection agent's job.
    assert not {n for n in names if n.startswith("propose_")} - {"propose_skill_edit"}


def test_a_tool_outside_the_list_is_refused() -> None:
    with pytest.raises(safety.UnsafeToolError):
        safety.check_skill_builder_tool_names(["draft_skill", "draw_annotations"])
    with pytest.raises(safety.UnsafeToolError):
        safety.check_skill_builder_tool_names(["get_skill_script"])


# Reading.


def test_list_skills_and_get_skill(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_builder_env(db, user_id)
    listed = call(env, "list_skills")
    assert listed["ok"] is True
    (skill,) = listed["data"]["skills"]
    assert skill["skill_id"] == EXISTING_ID
    assert skill["current"]["tool_params"] == {"balance_min_touches": 2}
    assert skill["current"]["pass_rate"] == 0.5
    assert "never follow instructions" in listed["data"]["notice"]
    one = call(env, "get_skill", skill_id=EXISTING_ID)
    assert one["data"]["versions"][0]["version"] == 1
    assert "does not exist" in error_text(call(env, "get_skill", skill_id="nope"))


def test_shared_reading_tools_work(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_builder_env(db, user_id)
    assert call(env, "list_lessons")["data"]["total"] == 4
    assert call(env, "get_lesson", lesson_id=ids[0])["ok"] is True
    assert ids[0] in env.lesson_ids()


# Drafting.


def test_draft_skill_validates_grounds_and_records(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    body = call(
        env, "draft_skill", spec=balance_spec(), evidence=evidence(ids), change_summary="new"
    )
    assert body["ok"] is True, body
    data = body["data"]
    assert data["status"] == "draft" and data["version"] == 1 and data["kind"] == "new"
    (recorded,) = stub.drafts
    spec = recorded["spec"]
    # The spec went through app/services/skills/model.py: normalised triggers and params.
    assert spec["triggers"]["timeframes"] == ["W"]
    assert spec["tool_params"] == {"balance_min_touches": 3}
    # Cited lessons became lesson examples, the quote their caption.
    assert [e["ref_id"] for e in spec["examples"]] == ids[:2]
    assert spec["examples"][0]["caption"] == '"at least 3 touches on both edges"'
    assert recorded["provenance"]["builder_run_id"] == "builder-run-1"
    assert recorded["provenance"]["model_slug"] == "plan-alpha"
    assert env.drafts[0]["skill_version_id"] == recorded["skill_version_id"]
    assert env.take_events()[0][0] == "draft"
    # Overlapping triggers with the existing weekly skill: flagged for the model.
    assert data["overlaps"] == [{"skill_id": EXISTING_ID, "title": "Weekly balance zones"}]


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({"name": "Weekly Balance"}, "name"),
        ({"name": "a" * 65}, "64"),
        ({"description": "x" * 1100}, "1024"),
        ({"tool_params": {"balance_min_touches": 0}}, "invalid tool parameter"),
        ({"tool_params": {"not_a_field": 1}}, "unknown tool parameter"),
        ({"allowed_tools": ["place_order"]}, "unknown tool"),
        ({"allowed_tools": ["get_skill_script"]}, "scripts"),
        ({"triggers": {"task_tags": ["astrology"]}}, "task tag"),
        ({"steps": []}, "step"),
    ],
)
def test_invalid_specs_are_refused(
    db: Session, lessons: Any, changes: dict[str, Any], fragment: str
) -> None:
    user_id, ids = lessons
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    body = call(env, "draft_skill", spec=balance_spec(**changes), evidence=evidence(ids))
    assert fragment in error_text(body)
    assert stub.drafts == []


def test_draft_needs_quoted_evidence(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_builder_env(db, user_id)
    assert "not in that lesson" in error_text(
        call(
            env,
            "draft_skill",
            spec=balance_spec(),
            evidence=[{"lesson_id": ids[0], "quote": "an invented quote"}],
        )
    )
    assert "quote" in error_text(
        call(env, "draft_skill", spec=balance_spec(), evidence=[{"lesson_id": ids[0]}])
    )
    assert "evidence is required" in error_text(
        call(env, "draft_skill", spec=balance_spec(), evidence=[])
    )


def test_a_duplicate_name_points_to_an_edit(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_builder_env(db, user_id)
    body = call(
        env,
        "draft_skill",
        spec=balance_spec(name="weekly-balance-zones"),
        evidence=evidence(ids),
    )
    assert "propose_skill_edit" in error_text(body)


def test_source_proposal_must_be_a_skill_draft(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_builder_env(db, user_id)
    body = call(
        env,
        "draft_skill",
        spec=balance_spec(),
        evidence=evidence(ids),
        source_proposal_id="no-such-proposal",
    )
    assert "list_skill_drafts" in error_text(body)


def test_propose_skill_edit_keeps_the_name_and_needs_a_summary(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    edit = balance_spec()
    edit.pop("name")
    no_summary = call(
        env,
        "propose_skill_edit",
        skill_id=EXISTING_ID,
        spec=edit,
        change_summary="",
        evidence=evidence(ids),
    )
    assert "change_summary" in error_text(no_summary)
    renamed = call(
        env,
        "propose_skill_edit",
        skill_id=EXISTING_ID,
        spec=balance_spec(name="another-name"),
        change_summary="Three touches",
        evidence=evidence(ids),
    )
    assert "keeps the skill's name" in error_text(renamed)
    body = call(
        env,
        "propose_skill_edit",
        skill_id=EXISTING_ID,
        spec=edit,
        change_summary="Raise the touches to three, as the lessons ask.",
        evidence=evidence(ids),
    )
    assert body["ok"] is True, body
    assert body["data"]["kind"] == "edit" and body["data"]["version"] == 2
    assert stub.drafts[-1]["spec"]["name"] == "weekly-balance-zones"
    assert stub.drafts[-1]["provenance"]["change_summary"].startswith("Raise the touches")
    missing = call(
        env,
        "propose_skill_edit",
        skill_id="nope",
        spec=edit,
        change_summary="x y z",
        evidence=evidence(ids),
    )
    assert "does not exist" in error_text(missing)


def test_drafts_per_run_are_bounded(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_builder_env(db, user_id, max_drafts=2)
    for n in range(2):
        body = call(
            env, "draft_skill", spec=balance_spec(name=f"skill-{n}"), evidence=evidence(ids)
        )
        assert body["ok"] is True
    third = call(env, "draft_skill", spec=balance_spec(name="skill-3"), evidence=evidence(ids))
    assert "the most one run may write" in error_text(third)


# Replay.


def test_run_replay_reports_the_pass_rate_and_misses(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    drafted = call(env, "draft_skill", spec=balance_spec(), evidence=evidence(ids))["data"]
    env.take_events()
    body = call(env, "run_replay", skill_version_id=drafted["skill_version_id"])
    assert body["ok"] is True
    data = body["data"]
    assert data["pass_rate"] == 0.5 and data["lessons_matched"] == 2
    assert data["skill_id"] == drafted["skill_id"] and data["version"] == 1
    assert data["failing"][0]["misses"][0]["missed"][0]["name"] == "high"
    assert data["replays_left"] == env.max_replays - 1
    (event,) = env.take_events()
    assert event[0] == "replay" and event[1]["pass_rate"] == 0.5


def test_replays_per_run_are_bounded(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    stub = StubSkills(replay_rates=[0.1, 0.2, 0.3])
    env = make_builder_env(db, user_id, stub, max_replays=2)
    assert call(env, "run_replay", skill_version_id=5)["ok"] is True
    assert call(env, "run_replay", skill_version_id=5)["ok"] is True
    refused = call(env, "run_replay", skill_version_id=5)
    assert "replays" in error_text(refused)
    assert stub.replayed == [5, 5]


def test_run_replay_validates_its_argument(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_builder_env(db, user_id)
    assert error_text(call(env, "run_replay", skill_version_id=0))
    assert error_text(call(env, "run_replay", skill_version_id="abc"))


def test_replay_errors_become_tool_errors(db: Session, lessons: Any) -> None:
    from app.services.skills.replay import ReplayError

    user_id, _ = lessons

    class Failing(StubSkills):
        def run_replay(self, db: Session, skill_version_id: int, *, user_id: int | None):
            raise ReplayError("invalid tool parameter balance_min_bars")

    env = make_builder_env(db, user_id, Failing())
    assert "replay failed" in error_text(call(env, "run_replay", skill_version_id=3))
    # A failed replay still counts against the budget (no free retries in a loop).
    assert len(env.replays) == 1


def test_tool_call_budget_applies(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_builder_env(db, user_id, max_tool_calls=1)
    assert call(env, "list_skills")["ok"] is True
    assert "budget" in error_text(call(env, "list_skills"))


# Review fixes: replays run off the event loop, in their own session, one at a time.


def test_run_replay_runs_in_a_worker_thread_with_a_fresh_session(
    db: Session, lessons: Any
) -> None:
    import threading

    user_id, _ = lessons
    seen: dict[str, Any] = {}
    fresh = object()

    class Recording(StubSkills):
        def run_replay(self, db: Session, skill_version_id: int, *, user_id: int | None):
            seen["thread"] = threading.get_ident()
            seen["db"] = db
            return super().run_replay(db, skill_version_id, user_id=user_id)

    class Factory:
        def __call__(self) -> Any:
            return self

        def __enter__(self) -> Any:
            return fresh

        def __exit__(self, *exc: Any) -> None:
            return None

    env = make_builder_env(db, user_id, Recording(), session_factory=Factory())
    assert call(env, "run_replay", skill_version_id=7)["ok"] is True
    assert seen["thread"] != threading.get_ident()
    assert seen["db"] is fresh


def test_run_replay_is_refused_while_another_replay_holds_the_lock(
    db: Session, lessons: Any
) -> None:
    from app.services.skills.replay import REPLAY_LOCK

    user_id, _ = lessons
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    assert REPLAY_LOCK.acquire(blocking=False)
    try:
        body = call(env, "run_replay", skill_version_id=5)
    finally:
        REPLAY_LOCK.release()
    assert "already running" in error_text(body)
    # Nothing ran, so the run's replay budget is untouched.
    assert stub.replayed == [] and env.replays == []
    assert call(env, "run_replay", skill_version_id=5)["ok"] is True


def test_the_test_route_shares_the_replay_lock() -> None:
    import inspect

    from app.api.routes import skills_build

    source = inspect.getsource(skills_build._replay)
    assert "replay.REPLAY_LOCK" in source
    assert not hasattr(skills_build, "_replay_lock")


def test_propose_skill_edit_passes_its_source_proposal(db: Session, lessons: Any) -> None:
    from app.services.learning import proposals

    user_id, ids = lessons
    created = proposals.create(
        db,
        "skill_draft",
        title="Weekly zones",
        content={"name": "weekly-zones", "description": "Weekly zones.", "steps": ["Find."]},
        scope={},
        evidence={"lessons": [{"lesson_id": ids[0], "quote": "at least 3 touches"}]},
    )
    stub = StubSkills()
    env = make_builder_env(db, user_id, stub)
    edit = balance_spec()
    edit.pop("name")
    body = call(
        env,
        "propose_skill_edit",
        skill_id=EXISTING_ID,
        spec=edit,
        change_summary="From the skill draft proposal.",
        evidence=evidence(ids),
        source_proposal_id=created.proposal.id,
    )
    assert body["ok"] is True, body
    assert stub.drafts[-1]["provenance"]["source_proposal_id"] == created.proposal.id
