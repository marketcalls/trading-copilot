"""Geometry matching of skill replay: tolerances in ATR and bars, partial credit, rejections."""

from __future__ import annotations

import pytest

from app.services.skills.replay_geometry import (
    Candidate,
    Frame,
    Target,
    Tolerance,
    credit,
    evaluate,
    target_from_drawing,
)

DAY = 86_400
T0 = 1_772_389_800
ATR = 4.0
FRAME = Frame(tuple(T0 + i * DAY for i in range(60)), ATR)
TOL = Tolerance(price_atr=0.5, time_bars=2)


def t(i: int) -> int:
    return T0 + i * DAY


def zone_target(
    left: int, right: int, high: float, low: float, outcome: str = "accepted"
) -> Target:
    drawing = {
        "tool": "zone",
        "semantic": "balance",
        "points": [{"time": t(left), "price": high}, {"time": t(right), "price": low}],
    }
    target = target_from_drawing(drawing, outcome)  # type: ignore[arg-type]
    assert target is not None
    return target


def zone_candidate(left: int, right: int, high: float, low: float) -> Candidate:
    return Candidate("zone", "any", ((t(left), high), (t(right), low)), "detect_balance_zones")


REFERENCE = zone_candidate(20, 40, 110.0, 100.0)


def one(target: Target, *candidates: Candidate):
    (result,) = evaluate([target], list(candidates), FRAME, TOL)
    return result


def test_exact_match_passes_with_full_score() -> None:
    result = one(zone_target(20, 40, 110.0, 100.0), REFERENCE)
    assert result.passed and result.score == 1.0
    names = [c["name"] for c in result.to_dict()["closest"]["components"]]
    assert names == ["high", "low", "start_time", "end_time"]


def test_price_0_4_atr_off_passes() -> None:
    result = one(zone_target(20, 40, 110.0 + 0.4 * ATR, 100.0 - 0.4 * ATR), REFERENCE)
    assert result.passed
    assert result.score == 1.0


def test_price_0_6_atr_off_fails_with_partial_credit() -> None:
    result = one(zone_target(20, 40, 110.0 + 0.6 * ATR, 100.0), REFERENCE)
    assert not result.passed
    components = {c["name"]: c for c in result.to_dict()["closest"]["components"]}
    assert components["high"]["passed"] is False
    assert components["high"]["distance"] == pytest.approx(0.6)
    # 0.1 ATR past a 0.5 tolerance keeps 80 percent of the credit.
    assert components["high"]["credit"] == pytest.approx(0.8)
    assert result.score == pytest.approx((0.8 + 1 + 1 + 1) / 4)
    assert result.reason == "closest candidate is outside the tolerance"


def test_time_within_two_bars_passes_and_beyond_fails() -> None:
    assert one(zone_target(22, 40, 110.0, 100.0), REFERENCE).passed
    late = one(zone_target(23, 40, 110.0, 100.0), REFERENCE)
    assert not late.passed
    components = {c["name"]: c for c in late.to_dict()["closest"]["components"]}
    assert components["start_time"]["distance"] == 3
    assert components["start_time"]["credit"] == pytest.approx(0.5)


def test_credit_falls_to_zero_at_twice_the_tolerance() -> None:
    assert credit(0.5, 0.5) == 1.0
    assert credit(0.75, 0.5) == pytest.approx(0.5)
    assert credit(1.0, 0.5) == 0.0
    assert credit(3.0, 0.5) == 0.0
    assert credit(0.0, 0.0) == 1.0
    assert credit(1.0, 0.0) == 0.0


def test_open_ended_zone_is_not_judged_on_its_end() -> None:
    # Dragged to the right edge of the chart: only the start counts.
    result = one(zone_target(20, 59, 110.0, 100.0), REFERENCE)
    assert result.passed
    names = [c["name"] for c in result.to_dict()["closest"]["components"]]
    assert "end_time" not in names


def test_no_candidate_fails_with_zero_score() -> None:
    result = one(zone_target(20, 40, 110.0, 100.0))
    assert not result.passed and result.score == 0.0
    assert result.reason == "the skill produced no zone candidate"


def test_rejection_passes_when_the_skill_leaves_the_drawing_out() -> None:
    rejected = zone_target(5, 15, 90.0, 80.0, "rejected")
    result = one(rejected, REFERENCE)
    assert result.passed and result.score == 1.0
    assert result.reason == "the skill leaves out what the user rejected"


def test_rejection_fails_when_the_skill_draws_it() -> None:
    rejected = zone_target(20, 40, 110.0, 100.0, "rejected")
    result = one(rejected, REFERENCE)
    assert not result.passed and result.score == 0.0
    assert result.to_dict()["closest"]["matched"] is True


def test_a_candidate_serves_one_target_only() -> None:
    first = zone_target(20, 40, 110.0, 100.0)
    second = zone_target(21, 40, 110.5, 100.5)
    results = evaluate([first, second], [REFERENCE], FRAME, TOL)
    assert [r.passed for r in results] == [True, False]


def test_levels_respect_sides_and_time() -> None:
    drawing = {"tool": "hline", "semantic": "swing_high", "points": [{"time": t(10), "price": 50}]}
    target = target_from_drawing(drawing, "accepted")
    assert target is not None and target.side == "high" and target.compare_time
    low = Candidate("level", "low", ((t(10), 50.0),), "detect_swings")
    high = Candidate("level", "high", ((t(11), 51.0),), "detect_swings")
    result = one(target, low, high)
    assert result.passed and result.best is not None and result.best.candidate is high


def test_support_lines_are_judged_on_price_only() -> None:
    drawing = {"tool": "hline", "semantic": "support", "points": [{"time": t(50), "price": 100}]}
    target = target_from_drawing(drawing, "accepted")
    assert target is not None and not target.compare_time
    far_in_time = Candidate("level", "low", ((t(5), 101.0),), "detect_swings")
    assert one(target, far_in_time).passed


def test_trend_line_anchor_beyond_the_window_uses_the_projected_price() -> None:
    drawing = {
        "tool": "ray",
        "semantic": "trend_up",
        "points": [{"time": t(10), "price": 100}, {"time": t(80), "price": 170}],
    }
    target = target_from_drawing(drawing, "accepted")
    assert target is not None and target.side == "low"
    # The line rises 1 per bar: at bar 30 it is at 120.
    candidate = Candidate("trendline", "low", ((t(10), 100.0), (t(30), 120.5)), "detect_swings")
    result = one(target, candidate)
    assert result.passed
    names = [c["name"] for c in result.to_dict()["closest"]["components"]]
    assert names == ["price_1", "time_1", "price_2"]


def test_uncovered_drawings_are_ignored() -> None:
    vline = {"tool": "vline", "semantic": "event", "points": []}
    assert target_from_drawing(vline, "accepted") is None
    supply = {
        "tool": "zone",
        "semantic": "supply",
        "points": [{"time": t(1), "price": 1}, {"time": t(2), "price": 2}],
    }
    assert target_from_drawing(supply, "accepted") is None
    marker = {"tool": "swing", "semantic": "HL", "points": [{"time": t(3), "price": 9}]}
    target = target_from_drawing(marker, "accepted")
    assert target is not None and target.kind == "level" and target.side == "low"


def test_frame_index_between_and_outside_bars() -> None:
    assert FRAME.index(t(3)) == 3.0
    assert FRAME.index(t(3) + 3600) == 3.0
    assert FRAME.index(t(3) + DAY - 3600) == 4.0
    assert FRAME.index(t(0) - 2 * DAY) == -2.0
    assert FRAME.index(t(59) + 3 * DAY) == 62.0


# Review fixes: rejections ignore candidates serving kept drawings; assignment is optimal.


def test_a_rejected_redraw_next_to_a_kept_zone_does_not_fail_the_lesson() -> None:
    frame = Frame(FRAME.times, 1.0)
    accepted = zone_target(10, 30, 105.0, 100.0)
    rejected = zone_target(11, 30, 105.3, 100.2, outcome="rejected")
    candidate = zone_candidate(10, 30, 105.1, 100.1)
    results = evaluate([accepted, rejected], [candidate], frame, TOL)
    assert [r.passed for r in results] == [True, True]
    assert results[1].reason == "the skill leaves out what the user rejected"
    # A second, separate candidate that matches the rejection still fails it.
    extra = zone_candidate(11, 30, 105.3, 100.2)
    results = evaluate([accepted, rejected], [candidate, extra], frame, TOL)
    assert [r.passed for r in results] == [True, False]


def _low_level(i: int, price: float) -> Target:
    drawing = {"tool": "swing", "semantic": "LL", "points": [{"time": t(i), "price": price}]}
    target = target_from_drawing(drawing, "accepted")
    assert target is not None
    return target


def _low_candidate(i: int, price: float) -> Candidate:
    return Candidate("level", "low", ((t(i), price),), "detect_swings")


def test_assignment_does_not_depend_on_drawing_order() -> None:
    frame = Frame(FRAME.times, 1.0)
    a = _low_level(50, 100.0)
    b = _low_level(51, 100.45)
    c1 = _low_candidate(50, 100.2)
    c2 = _low_candidate(52, 99.7)
    for targets in ([a, b], [b, a]):
        for candidates in ([c1, c2], [c2, c1]):
            results = evaluate(targets, candidates, frame, TOL)
            assert all(r.passed for r in results), (targets, candidates)
