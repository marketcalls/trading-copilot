"""The replay engine over stored lessons and cached bars.

Lessons are hand-built against the geometry the analysis tools produce on
the fixture series (tests/fixtures/replay_fixtures.py), then shifted by a
known number of ATRs or bars. Nothing here calls OpenAlgo: bars come from
the cache only (the autouse no-network guard would fail any socket).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.db.models.skill import Skill, SkillTestRun, SkillVersion
from app.db.repositories import settings as settings_repo
from app.services.analysis.prefs import AnalysisPrefs
from app.services.skills import replay as replay_mod
from app.services.skills.replay import (
    ReplayError,
    ReplaySubject,
    analysis_overrides,
    candidates_for,
    load_tolerance,
    replay,
    run_test,
)
from app.services.skills.replay_geometry import Tolerance
from tests.fixtures.replay_fixtures import (
    DAY,
    SYMBOL,
    Correction,
    balance_series,
    bar_time,
    hline,
    make_lesson,
    make_user,
    store_bars,
    trendline,
    zone,
)

BARS = balance_series()
AS_OF = bars_end = BARS[-1]["time"] + DAY
BALANCE = ReplaySubject(triggers={"task_tags": ["balance_zone"]}, tool_params={})


def reference() -> tuple[Any, float]:
    """The zone the tools draw with default preferences, and the ATR unit."""
    analysis = candidates_for(
        BARS, AnalysisPrefs(), {"zone"}, symbol=SYMBOL, exchange="NSE", timeframe="D"
    )
    (only,) = [c for c in analysis.candidates if c.kind == "zone"]
    return only, analysis.atr


@pytest.fixture
def user(db: Session) -> int:
    uid = make_user(db)
    store_bars(db, BARS)
    return uid


def edited_zone(shift_atr: float = 0.0, shift_bars: int = 0) -> Correction:
    ref, atr = reference()
    (left, high), (right, low) = ref.points
    proposal = zone(bar_time(10), bar_time(20), 95.0, 80.0)
    final = zone(
        left + shift_bars * DAY,
        right + shift_bars * DAY,
        high + shift_atr * atr,
        low - shift_atr * atr,
    )
    return Correction("edit", proposal, final)


def test_the_fixture_series_yields_one_zone() -> None:
    ref, atr = reference()
    assert ref.points[0][1] == 110.0 and ref.points[1][1] == 100.0
    assert 3.0 < atr < 5.0


def test_exact_match_passes(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    report = replay(db, BALANCE)
    assert (report.lessons_total, report.lessons_matched, report.lessons_passed) == (1, 1, 1)
    assert report.pass_rate == 1.0
    (result,) = report.results_json()
    assert result["status"] == "passed" and result["score"] == 1.0
    assert result["bars"] == len(BARS) and result["atr_source"] == "atr"
    assert result["details"][0]["outcome"] == "accepted"


def test_0_4_atr_off_passes_and_0_6_atr_off_fails(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone(0.4)], as_of=AS_OF, created_index=1)
    make_lesson(db, user, [edited_zone(0.6)], as_of=AS_OF, created_index=2)
    report = replay(db, BALANCE)
    statuses = [r["status"] for r in report.results_json()]
    assert statuses == ["passed", "failed"]
    assert report.pass_rate == 0.5
    failed = report.results_json()[1]
    # Partial credit: both price edges keep 80 percent, the times all of it.
    assert failed["score"] == pytest.approx((0.8 + 0.8 + 1 + 1) / 4, abs=1e-3)


def test_time_within_and_beyond_two_bars(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone(shift_bars=2)], as_of=AS_OF, created_index=1)
    make_lesson(db, user, [edited_zone(shift_bars=3)], as_of=AS_OF, created_index=2)
    report = replay(db, BALANCE)
    assert [r["status"] for r in report.results_json()] == ["passed", "failed"]


def test_tolerance_comes_from_the_app_setting(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone(0.6)], as_of=AS_OF)
    assert replay(db, BALANCE).pass_rate == 0.0
    settings_repo.set_value(db, "replay_tolerance", {"price_atr": 0.75, "time_bars": 2})
    db.commit()
    assert load_tolerance(db) == Tolerance(0.75, 2)
    report = replay(db, BALANCE)
    assert report.pass_rate == 1.0
    assert report.tolerance_json()["price_atr"] == 0.75


def test_invalid_tolerance_setting_falls_back_to_defaults(db: Session) -> None:
    settings_repo.set_value(db, "replay_tolerance", {"price_atr": -1, "time_bars": "x"})
    db.commit()
    assert load_tolerance(db) == Tolerance(0.5, 2)


def test_rejection_lessons(db: Session, user: int) -> None:
    ref, _ = reference()
    (left, high), (right, low) = ref.points
    # The user rejected a zone far from the range: the skill does not draw it.
    make_lesson(
        db,
        user,
        [Correction("reject", zone(bar_time(2), bar_time(12), 80.0, 70.0))],
        as_of=AS_OF,
        created_index=1,
    )
    # The user rejected the balance zone itself: the skill draws it, so it fails.
    make_lesson(
        db,
        user,
        [Correction("reject", zone(left, right, high, low))],
        as_of=AS_OF,
        created_index=2,
    )
    report = replay(db, BALANCE)
    assert [r["status"] for r in report.results_json()] == ["passed", "failed"]
    assert report.results_json()[1]["details"][0]["reason"] == (
        "the skill draws what the user rejected"
    )


def test_partial_credit_across_drawings(db: Session, user: int) -> None:
    ref, _ = reference()
    far = zone(bar_time(2), bar_time(12), 80.0, 70.0)
    make_lesson(db, user, [edited_zone(), Correction("accept", far)], as_of=AS_OF)
    (result,) = replay(db, BALANCE).results_json()
    assert result["status"] == "failed"
    assert [d["passed"] for d in result["details"]] == [True, False]
    assert 0.5 <= result["score"] < 1.0
    assert result["reason"] == "1 of 2 drawings did not match"


def test_missing_bars_are_skipped_without_any_fetch(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF, symbol="NOCACHE", created_index=1)
    make_lesson(db, user, [edited_zone()], as_of=AS_OF, created_index=2)
    report = replay(db, BALANCE)
    assert (report.lessons_matched, report.lessons_skipped, report.lessons_passed) == (2, 1, 1)
    skipped = report.results_json()[0]
    assert skipped["status"] == "skipped" and skipped["skip_code"] == "missing_bars"
    assert "open this chart" in skipped["reason"]
    # The pass rate counts only evaluated lessons.
    assert report.pass_rate == 1.0


def test_stale_cache_is_skipped(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF + 60 * DAY)
    (result,) = replay(db, BALANCE).results_json()
    assert result["skip_code"] == "stale_bars"


def test_the_forming_bar_is_left_out(db: Session, user: int) -> None:
    # The lesson was captured during the last bar: it is not part of the window.
    make_lesson(db, user, [edited_zone()], as_of=BARS[-1]["time"] + 3600)
    (result,) = replay(db, BALANCE).results_json()
    assert result["bars"] == len(BARS) - 1


def test_replay_is_deterministic(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone(0.4)], as_of=AS_OF, created_index=1)
    make_lesson(db, user, [edited_zone(0.6)], as_of=AS_OF, created_index=2)
    first = replay(db, BALANCE)
    second = replay(db, BALANCE)
    assert first.to_dict() == second.to_dict()
    assert first.fingerprint == second.fingerprint
    assert all(r["input_hash"] for r in first.results_json())


def test_tool_params_change_the_outcome(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    strict = ReplaySubject(
        triggers={"task_tags": ["balance_zone"]}, tool_params={"balance_min_bars": 40}
    )
    report = replay(db, strict)
    assert report.pass_rate == 0.0
    assert report.params["balance_min_bars"] == 40
    assert report.results_json()[0]["details"][0]["reason"] == (
        "the skill produced no zone candidate"
    )


def test_invalid_tool_params_raise(db: Session, user: int) -> None:
    with pytest.raises(ReplayError, match="balance_min_bars"):
        replay(db, ReplaySubject(triggers={}, tool_params={"balance_min_bars": 1}))


def test_analysis_overrides_flatten_groups_and_aliases() -> None:
    assert analysis_overrides(
        {
            "pivot_strength": 4,
            "detect_balance_zones": {"balance_min_touches": 3},
            "timeframes_note": "ignored",
        }
    ) == {"pivot_left": 4, "pivot_right": 4, "balance_min_touches": 3}


def test_triggers_select_lessons(db: Session, user: int) -> None:
    store_bars(db, BARS, symbol="OTHER")
    make_lesson(db, user, [edited_zone()], as_of=AS_OF, created_index=1)
    make_lesson(db, user, [edited_zone()], as_of=AS_OF, symbol="OTHER", created_index=2)
    only = ReplaySubject(triggers={"symbols": [SYMBOL], "task_tags": ["balance_zone"]}, tool_params={})
    report = replay(db, only)
    assert report.lessons_total == 2 and report.lessons_matched == 1
    weekly = ReplaySubject(triggers={"timeframes": ["W"]}, tool_params={})
    assert replay(db, weekly).lessons_matched == 0
    # A trend skill is not judged on zone lessons.
    trend = ReplaySubject(triggers={"task_tags": ["trend"]}, tool_params={})
    assert replay(db, trend).lessons_matched == 0


def test_swing_levels_and_trend_lines(db: Session, user: int) -> None:
    analysis = candidates_for(
        BARS,
        AnalysisPrefs(),
        {"level", "trendline"},
        symbol=SYMBOL,
        exchange="NSE",
        timeframe="D",
    )
    high = next(c for c in analysis.candidates if c.kind == "level" and c.side == "high")
    line = next(c for c in analysis.candidates if c.kind == "trendline" and c.side == "low")
    proposal = hline("swing_high", bar_time(5), 70.0)
    make_lesson(
        db,
        user,
        [
            Correction("edit", proposal, hline("swing_high", *high.points[0])),
            Correction(
                "edit",
                trendline("trend_up", (bar_time(1), 60.0), (bar_time(9), 70.0)),
                trendline("trend_up", line.points[0], line.points[1]),
            ),
        ],
        as_of=AS_OF,
    )
    report = replay(db, ReplaySubject(triggers={}, tool_params={}))
    (result,) = report.results_json()
    assert [d["kind"] for d in result["details"]] == ["level", "trendline"]
    assert result["status"] == "passed"


def test_weekly_lessons_use_bars_resampled_from_daily(db: Session, user: int) -> None:
    weekly = {**zone(bar_time(35), bar_time(53), 110.0, 100.0), "timeframe": "W"}
    make_lesson(db, user, [Correction("accept", weekly)], as_of=AS_OF, timeframe="W")
    (result,) = replay(db, ReplaySubject(triggers={}, tool_params={})).results_json()
    # 74 daily bars are about 11 weeks: too few for a weekly replay.
    assert result["skip_code"] == "missing_bars"
    assert "W bars" in result["reason"]


# Stored runs.


def make_version(db: Session, skill_id: str, version: int, tool_params: dict[str, Any]) -> int:
    row = SkillVersion(
        skill_id=skill_id,
        version=version,
        status="draft",
        title="Weekly balance zones",
        description="Balance zones the way the user marks them.",
        triggers={"task_tags": ["balance_zone"]},
        steps=["Find balance zones"],
        tool_params=tool_params,
        body_markdown="# Weekly balance zones",
        source="agent",
    )
    db.add(row)
    db.commit()
    return row.id


@pytest.fixture
def skill(db: Session) -> str:
    row = Skill(id=str(uuid.uuid4()), name="balance-zones", title="Balance zones")
    db.add(row)
    db.commit()
    return row.id


def test_run_test_stores_the_run_with_the_previous_pass_rate(
    db: Session, user: int, skill: str
) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    v1 = make_version(db, skill, 1, {"balance_min_bars": 40})
    v2 = make_version(db, skill, 2, {"balance_min_bars": 8})
    first = run_test(db, v1)
    assert first["status"] == "finished" and first["pass_rate"] == 0.0
    assert first["previous_pass_rate"] is None and first["trend"] == "unknown"
    second = run_test(db, v2)
    assert second["pass_rate"] == 1.0
    assert second["previous_pass_rate"] == 0.0
    assert second["trend"] == "better" and second["change"] == 1.0
    assert db.get(SkillVersion, v2).status == "testing"
    row = db.get(SkillTestRun, second["id"])
    assert row is not None and row.finished_at is not None
    assert row.tolerance["price_atr"] == 0.5 and row.tolerance["time_bars"] == 2
    assert row.results[0]["status"] == "passed"


def test_run_test_of_an_unknown_version(db: Session) -> None:
    with pytest.raises(ReplayError):
        run_test(db, 999_999)


def test_run_test_with_bad_params_stores_an_error(db: Session, user: int, skill: str) -> None:
    bad = make_version(db, skill, 1, {"balance_min_bars": 1})
    with pytest.raises(ReplayError):
        run_test(db, bad)
    rows = db.query(SkillTestRun).filter_by(skill_version_id=bad).all()
    assert [r.status for r in rows] == ["error"]


def test_compare_rates() -> None:
    assert replay_mod.compare_rates(0.5, 0.75)["trend"] == "worse"
    assert replay_mod.compare_rates(0.5, 0.5)["trend"] == "same"
    assert replay_mod.compare_rates(None, 0.5)["trend"] == "unknown"
