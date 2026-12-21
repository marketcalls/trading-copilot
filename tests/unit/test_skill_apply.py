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


def test_turn_params_override_only_readable_fields_and_the_skill_wins(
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
    # Acceptance fix D14: the followed skill's value wins over a model override.
    merged, added = state.overrides_for("detect_swings", {"pivot_left": 2, "pivot_right": 4})
    assert merged == {"pivot_left": 6, "pivot_right": 4} and added == {"pivot_left": 6}
    swings = state.record("detect_swings", added)
    assert swings["overruled"] == {"pivot_left": 2} and "pivot_left" in swings["note"]
    state.uses.clear()
    merged, added = state.overrides_for("detect_balance_zones", {"balance_min_touches": 3})
    assert merged == added == {"balance_min_touches": 3}
    note = state.record("detect_balance_zones", {"balance_min_touches": 3})
    assert note["sources"] == {"balance_min_touches": "skill (also passed by you)"}
    assert "overruled" not in note
    assert state.uses[0].to_dict()["restated"] == ["balance_min_touches"]
    state.uses.clear()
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


# Review fixes: a followed skill's params reach only calls inside its triggers.


def _fake_overrides(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def fake_call(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append({"name": name, **kwargs})
        return {"zones": [], "count": 0, "swings": [], "counts": {}, "trend": {}}

    monkeypatch.setattr(analysis, "_call", fake_call)
    return seen


def test_a_weekly_skill_does_not_change_a_15m_call(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(db, user)  # triggers W; balance_min_touches 3, balance_min_bars 6
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)
    env.timeframe = "15m"
    env.skills = TurnSkills()
    env.skills.follow(item)
    out = asyncio.run(analysis.detect_balance_zones(env))
    assert seen[-1]["overrides"] is None and "skill" not in out.data
    (dropped,) = env.skills.dropped
    assert dropped["tool"] == "detect_balance_zones"
    assert dropped["reason"].startswith("out of scope")
    assert env.skills.uses == []
    # The same skill on its own timeframe still applies.
    out = asyncio.run(analysis.detect_balance_zones(env, timeframe="W"))
    assert seen[-1]["overrides"] == {"balance_min_bars": 6, "balance_min_touches": 3}
    assert out.data["skill"]["version"] == 1


def test_symbol_triggers_are_checked_per_call(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(
        db,
        user,
        name="tcs-swings",
        title="TCS swings",
        triggers={"symbols": ["TCS"]},
        tool_params={"pivot_left": 5},
        allowed_tools=["detect_swings"],
    )
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)  # RELIANCE
    env.skills = TurnSkills()
    env.skills.follow(item)
    asyncio.run(analysis.detect_swings(env))
    assert seen[-1]["overrides"] is None
    asyncio.run(analysis.detect_swings(env, symbol="TCS"))
    assert seen[-1]["overrides"] == {"pivot_left": 5}


def test_top_down_gets_skill_params_only_when_every_stack_timeframe_is_in_scope(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(
        db,
        user,
        name="weekly-trend",
        title="Weekly trend",
        triggers={"timeframes": ["W", "M"]},
        tool_params={"pivot_left": 5},
        allowed_tools=["top_down_summary"],
    )
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    # The saved stack (M, W, D, 1h) leaves the skill's scope.
    asyncio.run(analysis.top_down_summary(env))
    assert seen[-1]["overrides"] is None
    assert env.skills.dropped[-1]["reason"].startswith("out of scope")
    asyncio.run(analysis.top_down_summary(env, timeframes=["M", "W"]))
    assert seen[-1]["overrides"] == {"pivot_left": 5}


def test_window_and_stack_the_model_passed_are_not_recorded_as_skill_params(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(
        db,
        user,
        triggers={},
        tool_params={"analysis_bars": 200, "balance_min_touches": 3, "topdown_stack": ["W", "D"]},
        allowed_tools=["detect_balance_zones", "top_down_summary"],
    )
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    out = asyncio.run(analysis.detect_balance_zones(env, bars=500))
    assert seen[-1]["overrides"] == {"balance_min_touches": 3}
    assert out.data["skill"]["params"] == {"balance_min_touches": 3}
    out = asyncio.run(analysis.top_down_summary(env, timeframes=["D"]))
    assert "topdown_stack" not in (seen[-1]["overrides"] or {})
    assert "skill" not in out.data or "topdown_stack" not in out.data["skill"]["params"]
    applied = env.skills.applied({"skills": []})
    assert applied["skills"][0]["params"] == {"balance_min_touches": 3}


def test_only_listed_skills_reach_agno(db: Session, user: int) -> None:
    from app.services.skills.loader import build_turn_skills

    approved_skill(db, user)
    other = approved_skill(
        db, user, name="tcs-swings", title="TCS swings", triggers={"symbols": ["TCS"]},
        tool_params={"pivot_left": 5}, allowed_tools=["detect_swings"],
    )  # fmt: skip
    skills = build_turn_skills(db, only=[other.skill_id])
    assert skills is not None
    assert [item.name for item in skills.loaded] == ["tcs-swings"]
    assert build_turn_skills(db, only=[]) is None


# Acceptance fix D14: the Analyst restated the best practice's close-based
# overrides; the skill's parameters must still be the ones that count.


def test_a_followed_skill_wins_over_restated_and_conflicting_overrides(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(
        db,
        user,
        tool_params={
            "balance_edge_source": "close",
            "balance_touch_source": "close",
            "balance_min_touches": 2,
        },
    )
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    model = {
        "balance_edge_source": "close",
        "balance_touch_source": "close",
        "balance_min_touches": 3,
        "balance_touch_tolerance_atr": 0.25,
    }
    out = asyncio.run(analysis.detect_balance_zones(env, bars=262, overrides=model))
    # The skill's 2 touches are used, not the model's 3; its other keys stay.
    assert seen[-1]["overrides"] == {**model, "balance_min_touches": 2}
    assert seen[-1]["bars"] == 262
    note = out.data["skill"]
    assert note["params"] == {
        "balance_edge_source": "close",
        "balance_touch_source": "close",
        "balance_min_touches": 2,
    }
    assert note["sources"]["balance_edge_source"] == "skill (also passed by you)"
    assert note["sources"]["balance_min_touches"] == "skill"
    assert note["overruled"] == {"balance_min_touches": 3}
    applied = env.skills.applied({"skills": []})
    assert applied["skills"][0]["params"]["balance_min_touches"] == 2
    trace = env.skills.trace()
    assert trace["uses"][0]["overruled"] == {"balance_min_touches": 3}
    assert trace["uses"][0]["restated"] == ["balance_edge_source", "balance_touch_source"]


# Acceptance fix D25: a related key that changes a skill key's effective value
# (here a per-timeframe touch count over the skill's balance_min_touches) is
# overruled like a same-key override, and recorded.


def test_a_per_timeframe_touch_override_cannot_mask_the_followed_skills_min_touches(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_skill(db, user, tool_params={"balance_min_touches": 4})  # triggers W
    (item,) = load_approved(db)
    seen = _fake_overrides(monkeypatch)
    env = _env(db, user)
    env.skills = TurnSkills()
    env.skills.follow(item)
    model = {"balance_min_touches_by_tf": {"W": 3}, "balance_min_bars": 9}
    out = asyncio.run(analysis.detect_balance_zones(env, timeframe="W", overrides=model))
    # The model's W entry is dropped; its unrelated key stays.
    assert seen[-1]["overrides"] == {"balance_min_bars": 9, "balance_min_touches": 4}
    note = out.data["skill"]
    assert note["params"] == {"balance_min_touches": 4}
    assert note["overruled"] == {"balance_min_touches_by_tf": {"W": 3}}
    assert "balance_min_touches_by_tf" in note["note"]
    trace = env.skills.trace()
    assert trace["uses"][0]["overruled"] == {"balance_min_touches_by_tf": {"W": 3}}
    # The effective count the call runs with is the skill's.
    from app.services.analysis.service import resolve_prefs

    assert resolve_prefs(db, seen[-1]["overrides"]).min_touches_for("W") == 4


def test_a_related_override_that_does_not_change_the_effect_is_kept(db: Session, user: int) -> None:
    approved_skill(db, user, tool_params={"balance_min_touches": 4})
    (item,) = load_approved(db)
    state = TurnSkills()
    state.follow(item)
    # An entry for another timeframe does not touch this W call.
    merged, added = state.overrides_for(
        "detect_balance_zones",
        {"balance_min_touches_by_tf": {"D": 3}},
        timeframes=["W"],
        symbol="X",
        exchange="NSE",
    )
    assert merged == {"balance_min_touches_by_tf": {"D": 3}, "balance_min_touches": 4}
    assert "overruled" not in state.record("detect_balance_zones", added or {})


def test_a_mode_switch_that_leaves_the_skills_atr_value_unused_is_overruled(
    db: Session, user: int
) -> None:
    approved_skill(db, user, tool_params={"balance_max_height_atr": 1.5})
    (item,) = load_approved(db)
    state = TurnSkills()
    state.follow(item)
    merged, added = state.overrides_for(
        "detect_balance_zones",
        {"balance_mode": "percent", "balance_max_range_pct": 4.0},
        timeframes=["W"],
        symbol="X",
        exchange="NSE",
        saved=get_analysis_prefs(db),
    )
    assert merged == {"balance_max_range_pct": 4.0, "balance_max_height_atr": 1.5}
    note = state.record("detect_balance_zones", added or {})
    assert note["overruled"] == {"balance_mode": "percent"}


def test_effective_value_reads_related_fields() -> None:
    from app.services.analysis.prefs import UNUSED, AnalysisPrefs, effective_value

    prefs = AnalysisPrefs(balance_min_touches=4, balance_min_touches_by_tf={"W": 3})
    assert effective_value(prefs, "balance_min_touches", "W") == 3
    assert effective_value(prefs, "balance_min_touches", "D") == 4
    percent = AnalysisPrefs(balance_mode="percent", swing_method="zigzag")
    assert effective_value(percent, "balance_max_height_atr") == UNUSED
    assert effective_value(percent, "balance_max_range_pct") == 3.0
    assert effective_value(percent, "pivot_left") == UNUSED
    assert effective_value(percent, "zigzag_pct") == UNUSED  # zigzag_mode is atr
    assert effective_value(AnalysisPrefs(), "zigzag_atr_mult") == UNUSED  # pivot swings


def test_a_skills_per_timeframe_count_does_not_overrule_the_count_of_another_timeframe(
    db: Session, user: int
) -> None:
    """Review of D25: a skill's balance_min_touches_by_tf {"W": 4} says nothing about D.

    The model's balance_min_touches on a D call changes only D's count, which
    the skill does not set, so it is kept and not recorded as overruled.
    """
    approved_skill(
        db,
        user,
        triggers={"timeframes": ["W", "D"], "task_tags": ["balance_zone"]},
        tool_params={"balance_min_touches_by_tf": {"W": 4}},
    )
    (item,) = load_approved(db)
    for timeframe in ("D", "W"):
        state = TurnSkills()
        state.follow(item)
        merged, added = state.overrides_for(
            "detect_balance_zones",
            {"balance_min_touches": 3},
            timeframes=[timeframe],
            symbol="X",
            exchange="NSE",
            saved=get_analysis_prefs(db),
        )
        assert merged == {"balance_min_touches": 3, "balance_min_touches_by_tf": {"W": 4}}
        assert "overruled" not in state.record("detect_balance_zones", added or {}), timeframe
    # Its own key is still overruled like any same-key override.
    state = TurnSkills()
    state.follow(item)
    merged, added = state.overrides_for(
        "detect_balance_zones",
        {"balance_min_touches_by_tf": {"W": 3}},
        timeframes=["W"],
        symbol="X",
        exchange="NSE",
        saved=get_analysis_prefs(db),
    )
    assert merged == {"balance_min_touches_by_tf": {"W": 4}}
    assert state.record("detect_balance_zones", added or {})["overruled"] == {
        "balance_min_touches_by_tf": {"W": 3}
    }


def test_effective_value_of_the_per_timeframe_key_is_only_its_entry() -> None:
    from app.services.analysis.prefs import UNUSED, AnalysisPrefs, effective_value

    prefs = AnalysisPrefs(balance_min_touches=2, balance_min_touches_by_tf={"W": 4})
    assert effective_value(prefs, "balance_min_touches_by_tf", "W") == 4
    assert effective_value(prefs, "balance_min_touches_by_tf", "D") == UNUSED
    assert effective_value(prefs, "balance_min_touches_by_tf", None) == UNUSED
    assert effective_value(AnalysisPrefs(), "balance_min_touches_by_tf", "W") == UNUSED
