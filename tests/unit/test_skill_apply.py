"""Trigger matching and the turn-scoped tool parameters of a followed skill."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.agents.env import ToolEnv
from app.agents.results import ToolResultStore
from app.agents.tools import analysis
from app.services.analysis.prefs import get_analysis_prefs, save_analysis_prefs
from app.services.skills import apply
from app.services.skills.apply import TurnSkills, phrase_hits, select_applicable_skills
from app.services.skills.loader import load_approved
from tests.fixtures.learning_fakes import make_user
from tests.fixtures.skill_core_fakes import approved_skill


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


def _names(selection: apply.SkillSelection) -> list[str]:
    return [item["name"] for item in selection.items]


def test_chart_triggers_filter(db: Session, user: int) -> None:
    approved_skill(db, user)  # W, balance_zone
    approved_skill(
        db,
        user,
        name="tcs-swings",
        title="TCS swings",
        triggers={"symbols": ["TCS"]},
        tool_params={"pivot_left": 5},
        allowed_tools=["detect_swings"],
    )
    weekly = select_applicable_skills(db, "RELIANCE", "NSE", ["D", "W"], ["balance_zone"])
    assert _names(weekly) == ["weekly-balance-zones"]
    daily_only = select_applicable_skills(db, "RELIANCE", "NSE", ["D"], ["balance_zone"])
    assert _names(daily_only) == []
    tcs = select_applicable_skills(db, "TCS", "NSE", ["D"], [])
    assert _names(tcs) == ["tcs-swings"]


def test_task_tags_filter_only_specific_requests(db: Session, user: int) -> None:
    approved_skill(db, user)
    assert _names(select_applicable_skills(db, "X", "NSE", ["W"], ["trend"])) == []
    # A general analysis request keeps tagged skills.
    general = select_applicable_skills(db, "X", "NSE", ["W"], ["analysis", "trend"])
    assert _names(general) == ["weekly-balance-zones"]
    assert _names(select_applicable_skills(db, "X", "NSE", ["W"], [])) == ["weekly-balance-zones"]
    # "zone" covers balance zones.
    assert _names(select_applicable_skills(db, "X", "NSE", ["W"], ["zone"])) == [
        "weekly-balance-zones"
    ]


def test_phrases_trigger_and_rank_first(db: Session, user: int) -> None:
    approved_skill(db, user)
    approved_skill(
        db,
        user,
        name="weekly-box",
        title="Weekly box",
        triggers={"phrases": ["weekly box"]},
        tool_params={"balance_max_zones": 2},
    )
    hit = select_applicable_skills(
        db, "X", "NSE", ["W"], ["trend"], text="Mark the Weekly-Box please"
    )
    assert _names(hit) == ["weekly-box"]
    assert hit.items[0]["phrases_matched"] == ["weekly box"]
    both = select_applicable_skills(
        db, "X", "NSE", ["W"], ["balance_zone"], text="weekly box and balance"
    )
    assert _names(both) == ["weekly-box", "weekly-balance-zones"]
    assert [i["label"] for i in both.items] == ["[S1]", "[S2]"]


def test_phrase_matching_is_whole_word() -> None:
    assert phrase_hits(["weekly box"], "the WEEKLY   box, now") == ["weekly box"]
    assert phrase_hits(["box"], "boxes everywhere") == []


def test_budget_and_records(db: Session, user: int) -> None:
    approved_skill(db, user)
    tight = select_applicable_skills(db, "X", "NSE", ["W"], [], budget=10)
    assert tight.items == [] and tight.skipped[0]["reason"] == "budget"
    selection = select_applicable_skills(db, "X", "NSE", ["W"], [])
    (record,) = selection.applied_records()
    assert record["version"] == 1 and record["label"] == "[S1]" and record["followed"] is False
    assert "Skill [S1] 'Weekly balance zones' v1" in selection.items[0]["rendered"]


def test_selection_is_deterministic(db: Session, user: int) -> None:
    for name in ("b-skill", "a-skill", "c-skill"):
        approved_skill(db, user, name=name, title=name, triggers={})
    first = select_applicable_skills(db, "X", "NSE", ["D"], [])
    again = select_applicable_skills(db, "X", "NSE", ["D"], [])
    assert _names(first) == _names(again) == ["a-skill", "b-skill", "c-skill"]


def test_turn_params_override_only_readable_fields_and_explicit_wins(
    db: Session, user: int
) -> None:
    approved_skill(db, user, tool_params={"balance_min_touches": 3, "pivot_left": 6},
                   allowed_tools=["detect_balance_zones", "detect_swings"])  # fmt: skip
    (item,) = load_approved(db)
    state = TurnSkills()
    assert state.overrides_for("detect_balance_zones", None) == (None, None)
    state.follow(item)
    merged, added = state.overrides_for("detect_balance_zones", None)
    assert merged == added == {"balance_min_touches": 3}
    merged, added = state.overrides_for("detect_swings", {"pivot_left": 2})
    assert merged == {"pivot_left": 2} and added is None
    note = state.record("detect_balance_zones", {"balance_min_touches": 3})
    assert note["cite_as"] == "Skill 'Weekly balance zones' v1"
    applied = state.applied({"skills": []})
    (entry,) = applied["skills"]
    assert entry["followed"] is True and entry["params"] == {"balance_min_touches": 3}
    assert entry["tools"] == ["detect_balance_zones"]
    trace = state.trace()
    assert trace["followed"] == [{"id": item.skill_id, "version": 1}]
    assert trace["uses"][0]["params"] == {"balance_min_touches": 3}


def _env(db: Session, user: int) -> ToolEnv:
    return ToolEnv(
        db=db,
        user_id=user,
        session_id="s",
        message_id="m",
        run_id="r",
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="W",
        ohlcv=None,
        indicators=None,
        annotations=None,
        settings=None,
        store=ToolResultStore(),
    )


def test_analysis_tool_uses_the_skill_params_for_the_turn_only(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(db, user)
    (item,) = load_approved(db)
    seen: list[Any] = []

    async def fake_call(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs.get("overrides"))
        return {"zones": [], "count": 0, "params": dict(kwargs.get("overrides") or {})}

    monkeypatch.setattr(analysis, "_call", fake_call)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    out = asyncio.run(analysis.detect_balance_zones(env))
    assert seen == [{"balance_min_bars": 6, "balance_min_touches": 3}]
    assert out.data["skill"]["version"] == 1
    assert out.data["skill"]["params"] == {"balance_min_bars": 6, "balance_min_touches": 3}
    # Never saved: the stored prefs are unchanged.
    assert get_analysis_prefs(db).balance_min_touches == 2
    # A turn without a followed skill passes the model's overrides untouched.
    plain = _env(db, user)
    out = asyncio.run(analysis.detect_balance_zones(plain, overrides={"balance_min_bars": 9}))
    assert seen[-1] == {"balance_min_bars": 9} and "skill" not in out.data


def test_params_that_do_not_validate_with_saved_prefs_are_dropped(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(
        db,
        user,
        tool_params={"adx_trend_threshold": 30},
        allowed_tools=["classify_trend"],
    )
    save_analysis_prefs(db, {"adx_trend_threshold": 10, "adx_strong_threshold": 25})
    (item,) = load_approved(db)

    async def fake_call(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"trend": {}, "overrides": kwargs.get("overrides")}

    monkeypatch.setattr(analysis, "_call", fake_call)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    # The skill's trend threshold (30) is above the saved strong threshold (25).
    out = asyncio.run(analysis.classify_trend(env))
    assert out.data["overrides"] is None and "skill" not in out.data
    assert env.skills.dropped[0]["tool"] == "classify_trend"


def test_skill_citations_need_the_applied_version() -> None:
    from app.agents.runner import cite_applied

    applied = {
        "skills": [
            {"id": "s1", "version": 3, "title": "Weekly balance zones", "label": "[S1]"},
            {"id": "s2", "version": 1, "title": "Daily swings", "label": None},
        ]
    }
    out = cite_applied(
        applied,
        ["Applied: Skill 'Weekly balance zones' v3", "Skill 'Daily swings' v2"],
    )
    assert [s["cited"] for s in out["skills"]] == [True, False]
    by_label = cite_applied(applied, ["Skill [S1] 'Something else' v3"])
    assert by_label["skills"][0]["cited"] is True


def test_a_skill_may_be_cited_by_its_skill_name() -> None:
    from app.agents.runner import cite_applied

    applied = {
        "skills": [
            {
                "id": "s1",
                "name": "weekly-balance-zones",
                "version": 2,
                "title": "Weekly balance zones",
                "label": "[S1]",
            }
        ]
    }
    assert cite_applied(applied, ["Skill 'weekly-balance-zones' v2"])["skills"][0]["cited"]
    # Another version of the same slug is not what was applied.
    assert not cite_applied(applied, ["Skill 'weekly-balance-zones' v1"])["skills"][0]["cited"]
    # A best practice with that text is a different kind of item.
    assert not cite_applied(applied, ["Best practice 'weekly-balance-zones' v2"])["skills"][0][
        "cited"
    ]
