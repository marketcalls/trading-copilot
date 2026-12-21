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
    only = ReplaySubject(
        triggers={"symbols": [SYMBOL], "task_tags": ["balance_zone"]}, tool_params={}
    )
    report = replay(db, only)
    # The symbol filter runs in SQL: only the TESTSYM lesson is read.
    assert report.lessons_total == 1 and report.lessons_matched == 1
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


def approve_version(db: Session, skill_id: str, version_id: int) -> None:
    """Make a version the skill's current approved one (as approve() would)."""
    row = db.get(SkillVersion, version_id)
    assert row is not None
    row.status = "approved"
    skill_row = db.get(Skill, skill_id)
    assert skill_row is not None
    skill_row.current_version = row.version
    db.commit()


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
    assert first["baseline"] is None
    approve_version(db, skill, v1)
    second = run_test(db, v2)
    assert second["pass_rate"] == 1.0
    assert second["previous_pass_rate"] == 0.0
    assert second["trend"] == "better" and second["change"] == 1.0
    assert second["baseline"]["version"] == 1 and second["baseline"]["role"] == "current"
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


# Review fixes: scope per drawing, baseline, coverage, older matches, interrupted runs.


def _on(correction: Correction, timeframe: str) -> Correction:
    before = {**correction.before, "timeframe": timeframe}
    after = {**correction.after, "timeframe": timeframe} if correction.after else None
    return Correction(correction.kind, before, after)


def test_drawings_outside_the_skill_timeframes_are_not_judged(db: Session, user: int) -> None:
    far_off = zone(bar_time(2), bar_time(6), 70.0, 61.0)
    weekly = _on(Correction("edit", zone(bar_time(1), bar_time(5), 90.0, 80.0), far_off), "W")
    make_lesson(db, user, [edited_zone(), weekly], as_of=AS_OF)
    daily_only = ReplaySubject(
        triggers={"timeframes": ["D"], "task_tags": ["balance_zone"]}, tool_params={}
    )
    report = replay(db, daily_only)
    (result,) = report.results_json()
    assert result["status"] == "passed"
    assert [d["timeframe"] for d in result["details"]] == ["D"]
    # A W-only skill does not see the lesson's D drawing either.
    weekly_only = ReplaySubject(
        triggers={"timeframes": ["W"], "task_tags": ["balance_zone"]}, tool_params={}
    )
    for entry in replay(db, weekly_only).results_json():
        assert {d["timeframe"] for d in entry["details"]} <= {"W"}


def test_baseline_is_the_current_approved_version_replayed_now(
    db: Session, user: int, skill: str
) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    v1 = make_version(db, skill, 1, {"balance_min_bars": 8})
    v2 = make_version(db, skill, 2, {"balance_min_bars": 40})
    v3 = make_version(db, skill, 3, {"balance_min_bars": 40})
    run_test(db, v1)
    approve_version(db, skill, v1)
    second = run_test(db, v2)
    assert second["previous_pass_rate"] == 1.0 and second["trend"] == "worse"
    db.get(SkillVersion, v2).status = "rejected"
    db.commit()
    # v3 is compared with the live v1, never with the rejected v2.
    third = run_test(db, v3)
    assert third["baseline"]["version"] == 1 and third["baseline"]["role"] == "current"
    assert third["previous_pass_rate"] == 1.0 and third["trend"] == "worse"
    # Replayed with the run's own tolerance, not read from v1's old run.
    settings_repo.set_value(db, "replay_tolerance", {"price_atr": 1.5, "time_bars": 3})
    db.commit()
    again = run_test(db, v3)
    assert again["baseline"]["tolerance"] == {"price_atr": 1.5, "time_bars": 3}


def test_older_matching_lessons_are_found_behind_newer_ones(
    db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF, created_index=1)
    for index in range(2, 6):
        make_lesson(db, user, [edited_zone()], as_of=AS_OF, symbol="OTHER", created_index=index)
    only = {"symbols": [SYMBOL], "task_tags": ["balance_zone"]}
    total, cases = replay_mod.select_cases(db, only, limit=1)
    assert [c.symbol for c, _ in cases] == [SYMBOL] and total == 1
    # The timeframe part pages through the lessons until it finds a match.
    monkeypatch.setattr(replay_mod, "SCAN_PAGE", 1)
    weekly = _on(edited_zone(), "W")
    make_lesson(db, user, [weekly], as_of=AS_OF, symbol="OTHER", created_index=0)
    total, cases = replay_mod.select_cases(db, {"timeframes": ["W"]}, limit=1)
    assert len(cases) == 1 and cases[0][1][0].timeframe == "W"
    assert total == 6


def _crypto_days(count: int) -> list[dict[str, Any]]:
    return [
        {
            "time": START_CRYPTO + i * DAY,
            "open": 100.0 + i,
            "high": 101.0 + i + (i % 7),
            "low": 99.0 + i - (i % 5),
            "close": 100.5 + i,
            "volume": 10.0,
        }
        for i in range(count)
    ]


START_CRYPTO = 1_767_205_800  # 2026-01-01 00:00 IST (a Thursday)


def test_weekly_bars_drop_periods_the_cache_does_not_cover(db: Session) -> None:
    from app.db.repositories import ohlcv as ohlcv_repo
    from tests.fixtures.replay_fixtures import add_coverage

    store_bars(db, BARS, cover=False)
    key = ohlcv_repo.SeriesKey(SYMBOL, "NSE", "D")
    # A hole over bars 20 to 39: weeks touching it were built from part of their days.
    add_coverage(
        db, key, [(BARS[0]["time"], BARS[19]["time"]), (BARS[40]["time"], BARS[-1]["time"])]
    )
    db.commit()
    window = replay_mod.CachedBars().read(db, SYMBOL, "NSE", "W", AS_OF, 50)
    assert not isinstance(window, replay_mod.Skip)
    assert window.dropped > 0
    start, end = BARS[20]["time"], BARS[39]["time"]
    # No kept week overlaps the hole (a W bar is stamped with its week's first day).
    assert not any(b["time"] <= end and b["time"] + 7 * DAY > start for b in window.bars)
    # Daily bars keep only the contiguous covered tail.
    daily = replay_mod.CachedBars().read(db, SYMBOL, "NSE", "D", AS_OF, 300)
    assert daily.bars[0]["time"] == BARS[40]["time"] and daily.dropped == 40


def test_a_read_cut_through_the_oldest_period_is_dropped(db: Session) -> None:
    from app.services.resample import SUNDAY, resample_daily

    days = _crypto_days(70)
    store_bars(db, days, symbol="BTCUSD", exchange="CRYPTO")
    to_ts = days[-1]["time"] + DAY
    window = replay_mod.CachedBars().read(db, "BTCUSD", "CRYPTO", "W", to_ts, 3)
    assert not isinstance(window, replay_mod.Skip) and window.bars
    from app.adapters.openalgo.exchanges import ist_date

    full = {
        row["ts"]: row
        for row in resample_daily(
            [{"ts": d["time"], **{k: d[k] for k in ("open", "high", "low", "close", "volume")},
              "oi": 0.0} for d in days],
            "W",
            today=ist_date(to_ts),
            week_last_weekday=SUNDAY,
        )
    }  # fmt: skip
    for bar in window.bars:
        reference_bar = full[bar["time"]]
        assert (bar["high"], bar["low"], bar["open"]) == (
            reference_bar["high"],
            reference_bar["low"],
            reference_bar["open"],
        )


def test_a_short_cached_window_is_flagged(db: Session, user: int) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    (result,) = replay(db, BALANCE).results_json()
    # 74 cached bars against the default analysis window of 300.
    assert result["partial_window"] is True and result["status"] == "passed"


def test_interrupted_test_runs_are_swept(db: Session, user: int, skill: str) -> None:
    from app.db.base import utcnow

    version_id = make_version(db, skill, 1, {})
    db.add(
        SkillTestRun(
            id="run-left", skill_version_id=version_id, status="running", started_at=utcnow()
        )
    )
    db.commit()
    assert replay_mod.sweep_interrupted(db) == 1
    row = db.get(SkillTestRun, "run-left")
    assert row.status == "error" and row.finished_at is not None
    assert "interrupted" in row.results[0]["error"]
    assert replay_mod.sweep_interrupted(db) == 0


# Acceptance fix D21: replay uses the window of the Analyst's own analysis call.


def _record_window(db: Session, user: int, lesson_id: str, start_index: int, bars: int) -> None:
    from app.db.models.chat import ChatToolResult
    from app.db.models.lesson import Lesson
    from tests.fixtures import metrics_fakes as mf

    chat = mf.session(db, user)
    message = mf.analysis(db, chat, at=mf.utc(2026, 12, 2))
    data = {
        "tool": "balance_zones",
        "timeframe": "D",
        "window": {"from": bar_time(start_index), "bars": bars + 1, "confirmed_bars": bars},
        "zones": [],
    }
    db.add(
        ChatToolResult(
            message_id=message.id,
            result_id="tr_1",
            tool="detect_balance_zones",
            args={"bars": bars + 1},
            ok=True,
            summary="",
            data=data,
        )
    )
    db.get(Lesson, lesson_id).agent_message_id = message.id
    db.commit()


def test_the_recorded_window_of_the_analysts_call_is_replayed(db: Session, user: int) -> None:
    lesson = make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    (plain,) = replay(db, BALANCE).results_json()
    assert plain["window_source"] == "prefs" and plain["bars"] == len(BARS)
    assert plain["status"] == "passed"
    # The Analyst's call started at bar 40, inside the range: on that window
    # the zone starts at bar 40, so the skill is judged on what it saw there.
    _record_window(db, user, lesson, 40, len(BARS) - 40)
    (result,) = replay(db, BALANCE).results_json()
    assert result["window_source"] == "recorded"
    assert result["windows"] == {"D": {"from": bar_time(40), "bars": len(BARS) - 40}}
    assert result["bars"] == len(BARS) - 40
    assert result["status"] == "failed"
    assert result["details"][0]["reason"] == "closest candidate is outside the tolerance"
    assert result["details"][0]["closest"]["candidate"]["points"][0]["time"] == bar_time(40)
    # A skill that sets its own window is replayed on that window instead.
    own = ReplaySubject(triggers=BALANCE.triggers, tool_params={"analysis_bars": 300})
    (windowed,) = replay(db, own).results_json()
    assert windowed["window_source"] == "prefs" and windowed["status"] == "passed"


# Acceptance fix D15: a looser rule that would accept a rejected zone fails it.


def test_a_rule_that_accepts_a_rejected_zone_fails_the_lesson(db: Session, user: int) -> None:
    # The first half of the range: not the detector's zone (it starts 5 bars
    # later and ends 12 bars earlier), but a balance zone by a 2-touch rule.
    rejected = zone(bar_time(30), bar_time(41), 110.0, 100.0)
    make_lesson(db, user, [Correction("reject", rejected)], as_of=AS_OF)
    loose = replay(db, BALANCE)
    (result,) = loose.results_json()
    detail = result["details"][0]
    assert result["status"] == "failed"
    assert detail["reason"] == "the skill's rule accepts the zone the user rejected"
    assert detail["rule"]["endorsed"] is True and detail["rule"]["min_touches"] == 2
    assert detail["closest"] is None or detail["closest"]["matched"] is False
    strict = ReplaySubject(triggers=BALANCE.triggers, tool_params={"balance_min_touches": 4})
    (passed,) = replay(db, strict).results_json()
    assert passed["status"] == "passed"
    assert passed["details"][0]["rule"]["endorsed"] is False
    assert "fewer than 4" in passed["details"][0]["rule"]["reason"]
    assert replay(db, strict).pass_rate > loose.pass_rate  # type: ignore[operator]


def test_accepted_zones_carry_the_rule_check_without_changing_the_outcome(
    db: Session, user: int
) -> None:
    make_lesson(db, user, [edited_zone()], as_of=AS_OF)
    (result,) = replay(db, BALANCE).results_json()
    assert result["status"] == "passed"
    assert result["details"][0]["rule"]["endorsed"] is True


def test_the_atr_is_warmed_up_on_bars_before_the_window(db: Session, user: int) -> None:
    """As the indicator service does: without warm-up the first 14 bars have no ATR."""
    ref, _ = reference()
    (_, high), (right, low) = ref.points
    final = zone(bar_time(36), right, high, low)
    lesson = make_lesson(
        db, user, [Correction("edit", zone(bar_time(10), bar_time(20), 95, 80), final)], as_of=AS_OF
    )
    _record_window(db, user, lesson, 36, len(BARS) - 36)
    (result,) = replay(db, BALANCE).results_json()
    assert result["bars"] == len(BARS) - 36
    assert result["status"] == "passed", result["details"]
    cold = candidates_for(
        BARS[36:], AnalysisPrefs(), {"zone"}, symbol=SYMBOL, exchange="NSE", timeframe="D"
    )
    assert [c for c in cold.candidates if c.kind == "zone"] == []


# Acceptance fix D24: replay merges a skill's touch count as a live call does.


def test_replay_prefs_clear_saved_per_timeframe_touches_like_a_live_call(db: Session) -> None:
    from app.services.analysis.prefs import save_analysis_prefs
    from app.services.analysis.service import resolve_prefs

    save_analysis_prefs(db, {"balance_min_touches_by_tf": {"W": 3}})
    for touches in (2, 3, 4):
        params = {"balance_min_touches": touches}
        replayed = replay_mod.replay_prefs(db, params)
        assert replayed.min_touches_for("W") == touches
        assert replayed.model_dump() == resolve_prefs(db, params).model_dump()
    # A skill that sets its own per-timeframe counts keeps them.
    both = replay_mod.replay_prefs(
        db, {"balance_min_touches": 2, "balance_min_touches_by_tf": {"W": 4}}
    )
    assert both.min_touches_for("W") == 4 and both.min_touches_for("D") == 2
    # Without a touch count the saved per-timeframe value still applies.
    assert replay_mod.replay_prefs(db, {"balance_min_bars": 9}).min_touches_for("W") == 3


def test_versions_that_differ_in_min_touches_replay_differently_with_a_saved_tf_count(
    db: Session, user: int
) -> None:
    from app.services.analysis.prefs import save_analysis_prefs

    # The saved per-timeframe count is on the lessons' timeframe, so before
    # the fix every version below replayed with 3 touches.
    save_analysis_prefs(db, {"balance_min_touches_by_tf": {"D": 3, "W": 3}})
    rejected = zone(bar_time(30), bar_time(41), 110.0, 100.0)
    make_lesson(db, user, [Correction("reject", rejected)], as_of=AS_OF)
    seen: dict[int, dict[str, Any]] = {}
    for touches in (2, 3, 4):
        subject = ReplaySubject(
            triggers=BALANCE.triggers, tool_params={"balance_min_touches": touches}
        )
        report = replay(db, subject)
        (result,) = report.results_json()
        assert report.params["balance_min_touches"] == touches
        assert report.params["balance_min_touches_by_tf"] == {}
        assert result["details"][0]["rule"]["min_touches"] == touches
        seen[touches] = result
    assert seen[2]["status"] == "failed" and seen[4]["status"] == "passed"
