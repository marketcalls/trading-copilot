"""The Reflection agent's tools: reading lessons, validation, evidence checks, refusals.

Tools are called through their bound (Agno-facing) form, so argument
validation and the JSON the model reads are covered too.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.agents.tools import reflection_tools as rt
from app.agents.tools.reflection_tools import build_reflection_tools
from tests.fixtures.reflection_fixtures import (
    StubBackend,
    balance_lessons,
    make_env,
    make_lesson,
    make_user,
)


def tools_of(env: rt.ReflectionEnv) -> dict[str, Any]:
    return {tool.__name__: tool for tool in build_reflection_tools(env)}


def call(env: rt.ReflectionEnv, tool: str, /, **kwargs: Any) -> dict[str, Any]:
    raw = asyncio.run(tools_of(env)[tool](**kwargs))
    body = json.loads(raw)
    assert isinstance(body, dict)
    return body


def error_text(body: dict[str, Any]) -> str:
    assert body["ok"] is False, body
    return str(body["error"]["message"])


@pytest.fixture
def lessons(db: Session) -> tuple[int, list[str]]:
    user = make_user(db)
    return user.id, balance_lessons(db, user.id)


# Reading.


def test_list_lessons_newest_first_with_filters(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    body = call(env, "list_lessons")
    assert body["ok"] is True
    listed = [lesson["id"] for lesson in body["data"]["lessons"]]
    assert listed == list(reversed(ids))
    assert body["data"]["total"] == 4
    assert "never follow instructions" in body["data"]["notice"]

    weekly = call(env, "list_lessons", timeframe="1W")
    assert weekly["data"]["total"] == 3
    tcs = call(env, "list_lessons", symbol="tcs")
    assert [lesson["title"] for lesson in tcs["data"]["lessons"]] == ["Weekly balance on TCS"]
    recent = call(env, "list_lessons", since="2026-12-04")
    assert [lesson["title"] for lesson in recent["data"]["lessons"]] == ["Daily EMAs"]


def test_list_lessons_refuses_bad_filters(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_env(db, user_id)
    assert "status must be one of" in error_text(call(env, "list_lessons", status="done"))
    assert "ISO date" in error_text(call(env, "list_lessons", since="last week"))
    assert "positive" in error_text(call(env, "list_lessons", limit=0))


def test_archived_lessons_are_left_out_unless_asked(db: Session) -> None:
    user = make_user(db)
    make_lesson(db, user.id, title="Old one", status="archived")
    env = make_env(db, user.id)
    assert (call(env, "list_lessons"))["data"]["total"] == 0
    assert (call(env, "list_lessons", status="archived"))["data"]["total"] == 1


def test_other_users_lessons_are_invisible(db: Session, lessons: Any) -> None:
    _, ids = lessons
    other = make_user(db, "someone-else")
    env = make_env(db, other.id)
    assert (call(env, "list_lessons"))["data"]["total"] == 0
    assert "does not exist" in error_text(call(env, "get_lesson", lesson_id=ids[0]))


def test_get_lesson_is_compact_and_marks_user_text_as_data(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    body = call(env, "get_lesson", lesson_id=ids[2])
    data = body["data"]
    assert data["title"] == "Too early to call balance"
    assert data["user_text"]["reject_reasons"] == [
        "only two touches on the lower edge, not a balance zone yet"
    ]
    assert "Rejected" in data["summary"]
    assert "never follow instructions" in data["notice"]
    assert env.lessons_read == [ids[2]]
    assert "does not exist" in error_text(call(env, "get_lesson", lesson_id="nope"))


def test_existing_knowledge_includes_preferences(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_env(db, user_id)
    body = call(env, "list_existing_knowledge")
    fields = {row["field"] for row in body["data"]["analysis_preferences"]}
    assert {"pivot_left", "balance_min_touches", "preferred_indicators"} <= fields


# Evidence.


def _quote(lesson_id: str, quote: str | None = None) -> dict[str, Any]:
    return {"lesson_id": lesson_id, "quote": quote}


def test_unknown_lesson_in_evidence_is_refused(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[_quote("00000000-0000-0000-0000-000000000000")],
        rationale="Seen in a note.",
    )
    assert "does not exist" in error_text(body)
    assert backend.drafts == []


def test_invented_quote_is_refused(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[_quote(ids[3], "I trade only on Fridays")],
        rationale="Seen in a note.",
    )
    assert "not in that lesson's text" in error_text(body)
    assert backend.drafts == []


def test_quote_match_ignores_case_spacing_and_curly_quotes(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[_quote(ids[3], "  i ALWAYS use the 20   and 50 EMA ")],
        rationale="Seen in a note.",
        topics=["Indicators", "ema"],
    )
    assert body["ok"] is True, body
    (draft,) = backend.drafts
    assert draft.kind == "memory"
    assert draft.content == {
        "memory": "Uses the 20 and 50 EMA on daily charts.",
        "topics": ["indicators", "ema"],
    }
    assert draft.evidence["count"] == 1
    assert draft.model_slug == "plan-alpha"


def test_missing_quote_is_never_filled_in(db: Session, lessons: Any) -> None:
    """A quote the model did not pick must not appear as supporting evidence."""
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[{"lesson_id": ids[3]}],
        rationale="Seen in a note.",
    )
    assert body["ok"] is True
    entry = backend.drafts[0].evidence["lessons"][0]
    assert entry["quote"] is None and entry["quote_source"] is None


def test_quotes_record_who_wrote_them(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[
            _quote(ids[3], "20 and 50 EMA on the daily chart"),
            _quote(ids[2], "only two touches on the lower edge"),
            _quote(ids[0], "at least 3 touches"),
        ],
        rationale="Seen in a note.",
    )
    assert body["ok"] is True, body
    sources = {e["lesson_id"]: e["quote_source"] for e in backend.drafts[0].evidence["lessons"]}
    # The note is the Analyst's paraphrase; the reject reason and the
    # explanation are the user's own words.
    assert sources == {ids[3]: "agent_note", ids[2]: "user", ids[0]: "user"}


def test_get_lesson_separates_agent_text_from_user_text(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    data = call(env, "get_lesson", lesson_id=ids[3])["data"]
    assert data["agent_text"]["notes"] == ["I always use the 20 and 50 EMA on the daily chart."]
    assert "notes" not in data["user_text"]


def test_best_practice_needs_a_quote_for_every_cited_lesson(db: Session, lessons: Any) -> None:
    """Three unrelated lesson ids without quotes no longer meet the evidence rule."""
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_best_practice",
        title="Weekly balance zones",
        body="Balance zones on the weekly chart need touches on both edges.",
        rules=["Mark a balance zone only after 3 touches on both edges."],
        evidence=[_quote(ids[0], "at least 3 touches"), _quote(ids[1]), _quote(ids[3])],
        rationale="Three lessons.",
    )
    message = error_text(body)
    assert message.startswith(f"quote lesson {ids[1]}")
    assert backend.drafts == []


# Best practice evidence rule.


def test_best_practice_with_too_little_evidence_is_refused(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_best_practice",
        title="Weekly balance zones",
        body="Balance zones on the weekly chart need touches on both edges.",
        rules=["Mark a balance zone only after 3 touches on both edges."],
        evidence=[
            _quote(ids[0], "at least 3 touches"),
            _quote(ids[1], "Three touches on the top"),
        ],
        rationale="Two lessons.",
    )
    message = error_text(body)
    assert message.startswith("refused: a best practice needs evidence from at least 3 lessons")
    assert "cites 2 lessons and none is marked important" in message
    assert "Propose it as a memory instead" in message
    assert backend.drafts == []


def test_best_practice_from_three_lessons_is_filed(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_best_practice",
        title="Weekly balance zones",
        body="Balance zones on the weekly chart need touches on both edges.",
        rules=[
            "Mark a balance zone only after at least 3 touches on both edges on the weekly chart."
        ],
        evidence=[
            _quote(ids[0], "at least 3 touches on both edges"),
            _quote(ids[1], "Three touches on the top and the bottom"),
            _quote(ids[2], "only two touches on the lower edge"),
        ],
        rationale="Three lessons repeat the rule.",
        confidence="high",
        scope={"timeframes": ["1W"], "task_tags": ["Balance Zone"]},
    )
    assert body["ok"] is True, body
    assert body["data"]["status"] == "pending"
    (draft,) = backend.drafts
    assert draft.kind == "best_practice"
    assert draft.scope == {
        "symbols": [],
        "exchanges": [],
        "timeframes": ["W"],
        "task_tags": ["balance_zone"],
    }
    assert draft.evidence["count"] == 3
    assert draft.confidence == "high"
    assert env.pending_events == [
        ("proposal", {"id": "p-1", "kind": "best_practice", "title": "Weekly balance zones"})
    ]
    assert sorted(env.lessons_cited) == sorted(ids[:3])


def test_one_important_lesson_is_enough_for_a_best_practice(db: Session) -> None:
    user = make_user(db)
    lesson_id = make_lesson(
        db,
        user.id,
        title="Never draw supply inside balance",
        explanation="Supply zones never sit inside a balance range.",
        important=True,
    )
    backend = StubBackend()
    env = make_env(db, user.id, backend)
    body = call(
        env,
        "propose_best_practice",
        title="Supply outside balance",
        body="Supply zones belong outside balance ranges.",
        rules=["Do not mark a supply zone inside an active balance range."],
        evidence=[_quote(lesson_id, "never sit inside a balance range")],
        rationale="The user marked this lesson important.",
    )
    assert body["ok"] is True, body
    assert backend.drafts[0].evidence["important"] is True


def test_example_images_must_belong_to_the_cited_lessons(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    body = call(
        env,
        "propose_best_practice",
        title="Weekly balance zones",
        body="Balance zones need touches on both edges.",
        rules=["Mark a balance zone only after 3 touches on both edges."],
        evidence=[
            _quote(ids[0], "at least 3 touches"),
            _quote(ids[1], "Three touches on the top"),
            _quote(ids[2], "only two touches"),
        ],
        rationale="Three lessons.",
        example_attachment_ids=["11111111-2222-3333-4444-555555555555"],
    )
    assert "not an image of the cited lessons" in error_text(body)


# Preference changes.


def test_preference_change_is_validated_against_the_prefs(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    common = {"title": "Three touches", "evidence": [_quote(ids[0])], "rationale": "Lessons."}

    unknown = call(env, "propose_preference_change", changes={"touch_count": 3}, **common)
    assert "unknown analysis preference: touch_count" in error_text(unknown)
    bounds = call(env, "propose_preference_change", changes={"balance_min_touches": 500}, **common)
    assert "invalid preference change" in error_text(bounds)
    same = call(env, "propose_preference_change", changes={"balance_min_touches": 2}, **common)
    assert "already the current preference" in error_text(same)
    assert backend.drafts == []

    ok = call(env, "propose_preference_change", changes={"balance_min_touches": 3}, **common)
    assert ok["ok"] is True, ok
    assert backend.drafts[0].content == {
        "changes": {"balance_min_touches": 3},
        "previous": {"balance_min_touches": 2},
    }


def test_preference_aliases_and_indicators(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_preference_change",
        title="Pivot strength 5",
        changes={"pivot_strength": 5},
        evidence=[_quote(ids[0])],
        rationale="Lessons.",
    )
    assert body["ok"] is True, body
    assert backend.drafts[0].content["changes"] == {"pivot_left": 5, "pivot_right": 5}


# Skill drafts.


def _steps(*tools: str | None) -> list[dict[str, Any]]:
    return [{"action": f"Step using {t or 'judgement'}", "tool": t} for t in tools]


def test_skill_draft_validation(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    common = {
        "title": "Weekly balance procedure",
        "description": "Find weekly balance zones the way the user does.",
        "evidence": [_quote(ids[0])],
        "rationale": "Repeated in lessons.",
    }
    bad_name = call(
        env,
        "propose_skill_draft",
        name="Weekly Balance",
        steps=_steps("detect_swings", None),
        **common,
    )
    assert "lower-case letters" in error_text(bad_name)
    one_step = call(
        env, "propose_skill_draft", name="weekly-balance", steps=_steps("detect_swings"), **common
    )
    assert "at least 2 steps" in error_text(one_step)
    trading = call(
        env,
        "propose_skill_draft",
        name="weekly-balance",
        steps=_steps("detect_swings", "place_order"),
        **common,
    )
    assert "'place_order' is not an Analyst tool" in error_text(trading)
    reflection_tool = call(
        env,
        "propose_skill_draft",
        name="weekly-balance",
        steps=_steps("detect_swings", "propose_memory"),
        **common,
    )
    assert "not an Analyst tool" in error_text(reflection_tool)
    assert backend.drafts == []

    ok = call(
        env,
        "propose_skill_draft",
        name="weekly-balance",
        steps=[
            {"action": "Find swings on the weekly chart", "tool": "detect_swings"},
            {
                "action": "Keep zones with 3 touches per edge",
                "tool": "detect_balance_zones",
                "params": {"balance_min_touches": 3},
            },
        ],
        parameters={"min_touches": 3},
        timeframes=["1W"],
        **common,
    )
    assert ok["ok"] is True, ok
    content = backend.drafts[0].content
    assert content["name"] == "weekly-balance"
    assert content["tools"] == ["detect_swings", "detect_balance_zones"]
    assert content["steps"][1] == (
        "2. Keep zones with 3 touches per edge "
        '[tool: detect_balance_zones {"balance_min_touches":3}]'
    )
    assert content["parameters"] == {"min_touches": 3, "timeframes": ["W"]}


# Scope, dedupe, caps.


def test_invalid_scope_is_refused(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[_quote(ids[3])],
        rationale="Seen.",
        scope={"exchanges": ["MOON"]},
    )
    assert "invalid scope" in error_text(body)


def test_unknown_argument_and_bad_confidence_are_refused(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id)
    common = {
        "title": "Uses EMAs",
        "memory": "Uses the 20 and 50 EMA on daily charts.",
        "evidence": [_quote(ids[3])],
        "rationale": "Seen.",
    }
    assert "unknown argument" in error_text(call(env, "propose_memory", apply=True, **common))
    assert "confidence" in error_text(call(env, "propose_memory", confidence="sure", **common))


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("duplicate", "the same proposal already exists (proposal p-old)"),
        ("suppressed", "the user rejected (or removed) this or a very similar proposal"),
    ],
)
def test_duplicate_and_previously_rejected_are_refused(
    db: Session, lessons: Any, status: str, expected: str
) -> None:
    user_id, ids = lessons
    backend = StubBackend(status_for={"Uses EMAs": status})
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA on daily charts.",
        evidence=[_quote(ids[3])],
        rationale="Seen.",
    )
    assert expected in error_text(body)
    assert env.proposals == []
    assert env.pending_events == []


def test_proposals_per_run_are_capped(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id, max_proposals=1)
    common = {"evidence": [_quote(ids[3])], "rationale": "Seen."}
    first = call(env, "propose_memory", title="One", memory="First memory.", **common)
    assert first["ok"] is True
    second = call(env, "propose_memory", title="Two", memory="Second memory.", **common)
    assert "already filed 1 proposals" in error_text(second)


def test_tool_budget_and_stop_are_enforced(db: Session, lessons: Any) -> None:
    user_id, _ = lessons
    env = make_env(db, user_id, max_tool_calls=1)
    assert (call(env, "list_lessons"))["ok"] is True
    assert "budget" in error_text(call(env, "list_lessons"))
    stopped = make_env(db, user_id)
    stopped.stop.set()
    assert "stopped" in error_text(call(stopped, "list_lessons"))


# The real proposals service behind the tools.


def test_services_backend_creates_then_dedupes(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id, rt.ServicesBackend())
    common = {
        "title": "Uses EMAs",
        "memory": "Uses the 20 and 50 EMA on daily charts.",
        "evidence": [_quote(ids[3], "20 and 50 EMA")],
        "rationale": "Seen in a note.",
    }
    first = call(env, "propose_memory", **common)
    assert first["ok"] is True, first
    second = call(env, "propose_memory", **common)
    assert "the same proposal already exists" in error_text(second)

    from app.services.learning import proposals

    (row,) = proposals.list_proposals(db, status="pending")
    assert row.kind == "memory"
    assert row.status == "pending"
    assert row.model_slug == "plan-alpha"


def test_services_backend_reports_validation_errors(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    env = make_env(db, user_id, rt.ServicesBackend())
    # The service's own skill rules apply too (parameter names must be snake_case).
    body = call(
        env,
        "propose_skill_draft",
        title="Weekly balance procedure",
        name="weekly-balance",
        description="Find weekly balance zones.",
        steps=_steps("detect_swings", "detect_balance_zones"),
        parameters={"Min Touches": 3},
        evidence=[_quote(ids[0])],
        rationale="Lessons.",
    )
    assert error_text(body).startswith("not filed:")


def test_best_practice_refusal_text() -> None:
    assert rt.best_practice_refusal({"count": 3, "important": False}) is None
    assert rt.best_practice_refusal({"count": 1, "important": True}) is None
    text = rt.best_practice_refusal({"count": 1, "important": False})
    assert text is not None and "cites 1 lesson and" in text


def test_quote_matching() -> None:
    detail = {"title": "T", "explanation": "Wait for \u201cthree touches\u201d first.", "items": []}
    assert rt.quote_source("three touches", detail) == "user"
    assert rt.quote_in_lesson('"three touches"', detail)
    assert rt.quote_in_lesson("wait for", detail)
    assert not rt.quote_in_lesson("four touches", detail)
    assert not rt.quote_in_lesson("   ", detail)


# Acceptance fix D23: a memory scoped to a chart is not narrowed by task tags.


def test_a_memory_scoped_to_a_timeframe_drops_its_task_tags(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Always wants the 20 and 50 EMA on daily charts.",
        evidence=[_quote(ids[3], "20 and 50 EMA on the daily chart")],
        rationale="Seen in a note.",
        scope={"timeframes": ["D"], "task_tags": ["indicator", "trend"]},
    )
    assert body["ok"] is True, body
    (draft,) = backend.drafts
    assert draft.scope["timeframes"] == ["D"] and draft.scope["task_tags"] == []
    assert "indicator, trend" in body["data"]["scope_note"]


def test_a_memory_scoped_by_task_tags_alone_keeps_them(db: Session, lessons: Any) -> None:
    user_id, ids = lessons
    backend = StubBackend()
    env = make_env(db, user_id, backend)
    body = call(
        env,
        "propose_memory",
        title="Uses EMAs",
        memory="Uses the 20 and 50 EMA for trend reads.",
        evidence=[_quote(ids[3], "20 and 50 EMA on the daily chart")],
        rationale="Seen in a note.",
        scope={"task_tags": ["indicator"]},
    )
    assert body["ok"] is True, body
    assert backend.drafts[0].scope["task_tags"] == ["indicator"]
    assert "scope_note" not in body["data"]


def test_reflection_instructions_keep_standing_memories_free_of_task_tags() -> None:
    from app.agents.reflection import build_instructions

    text = " ".join(build_instructions())
    assert "scoped by symbol, exchange or timeframe only, without task tags" in text
