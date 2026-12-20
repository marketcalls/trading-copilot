"""Swing detection: pivot strength, zigzag percent and ATR modes, labels, equal levels, gaps."""

from __future__ import annotations

import itertools
import json

import pytest

from app.services.analysis.models import Swing
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.swings import alternate, detect_swings, find_pivots, label_swings
from tests.fixtures.analysis import DAY0, HOUR, constant, hl_bars, ohlc_bars, path_bars


def _kinds(swings: list[Swing]) -> list[tuple[str, int]]:
    return [(s.kind, s.index) for s in swings]


# Pivot strength.


def test_pivot_strength_filters_minor_bumps() -> None:
    highs = [10, 10.5, 11, 11.5, 12, 11.8, 12.2, 13, 14, 13, 12, 11, 10, 9.5]
    bars = hl_bars(highs, [h - 1 for h in highs])
    weak = [p.index for p in find_pivots(bars, 1, 1) if p.kind == "high"]
    strong = [p.index for p in find_pivots(bars, 3, 3) if p.kind == "high"]
    assert weak == [4, 8]  # the bump at 4 counts at strength 1
    assert strong == [8]  # but not at strength 3


def test_pivot_left_and_right_are_independent() -> None:
    highs = [1, 2, 3, 9, 4, 5, 6, 7, 8, 7]
    bars = hl_bars(highs, [h - 0.5 for h in highs])
    # Three bars on the left, one on the right: index 3 is a pivot high.
    assert [p.index for p in find_pivots(bars, 3, 1) if p.kind == "high"] == [3, 8]
    # Five on the right: index 8 is too new to be confirmed.
    assert [p.index for p in find_pivots(bars, 3, 5) if p.kind == "high"] == [3]


def test_flat_top_yields_exactly_one_pivot() -> None:
    highs = [1, 2, 3, 5, 5, 3, 2, 1]
    bars = hl_bars(highs, [h - 0.5 for h in highs])
    assert [p.index for p in find_pivots(bars, 2, 2) if p.kind == "high"] == [3]


def test_newest_bars_cannot_be_pivots() -> None:
    highs = [1, 2, 3, 4, 5, 6, 9, 8]
    bars = hl_bars(highs, [h - 0.5 for h in highs])
    assert [p for p in find_pivots(bars, 2, 2) if p.kind == "high"] == []


def test_invalid_pivot_strength_is_refused() -> None:
    with pytest.raises(ValueError):
        find_pivots(hl_bars([1, 2, 3], [0, 1, 2]), 0, 2)


# Alternation.


def test_alternate_keeps_the_more_extreme_of_a_run() -> None:
    pivots = [
        Swing(1, 10.0, "high", 1),
        Swing(2, 12.0, "high", 2),
        Swing(3, 8.0, "low", 3),
        Swing(4, 7.0, "low", 4),
        Swing(5, 11.0, "high", 5),
    ]
    assert _kinds(alternate(pivots)) == [("high", 2), ("low", 4), ("high", 5)]


def test_alternate_keeps_the_earlier_one_on_a_tie() -> None:
    pivots = [Swing(1, 10.0, "high", 1), Swing(2, 10.0, "high", 2)]
    assert _kinds(alternate(pivots)) == [("high", 1)]


def test_outside_bar_is_both_a_low_and_a_high_in_alternating_order() -> None:
    pivots = [Swing(1, 8.0, "high", 1), Swing(3, 9.0, "high", 3), Swing(3, 1.0, "low", 3)]
    # The low continues the alternation first; then the high at the same bar.
    assert _kinds(alternate(pivots)) == [("high", 1), ("low", 3), ("high", 3)]


def test_pivot_alternate_off_keeps_raw_pivots() -> None:
    # Rising lows: no low pivot separates the two high pivots at 1 and 3.
    bars = hl_bars([1, 3, 2, 4, 3], [0, 1, 1.5, 2, 2.5])
    raw = detect_swings(
        bars, "pivot", AnalysisPrefs(pivot_left=1, pivot_right=1, pivot_alternate=False)
    )
    alt = detect_swings(bars, "pivot", AnalysisPrefs(pivot_left=1, pivot_right=1))
    assert _kinds(raw) == [("high", 1), ("high", 3)]
    assert _kinds(alt) == [("high", 3)]
    # The second raw high is still labelled against the first.
    assert raw[1].label == "HH"


# Labels.

UP_DOWN = [100, 110, 105, 115, 108, 112, 102, 109, 98]


def test_hh_hl_lh_ll_labelling() -> None:
    bars = path_bars(UP_DOWN)
    swings = detect_swings(bars, "pivot", AnalysisPrefs(pivot_left=2, pivot_right=2))
    assert [(s.kind, s.index, s.price, s.label) for s in swings] == [
        ("high", 5, 110.5, None),
        ("low", 10, 104.5, None),
        ("high", 15, 115.5, "HH"),
        ("low", 20, 107.5, "HL"),
        ("high", 25, 112.5, "LH"),
        ("low", 30, 101.5, "LL"),
        ("high", 35, 109.5, "LH"),
    ]
    assert not any(s.equal for s in swings)


def test_equal_highs_are_flagged_and_unlabelled() -> None:
    bars = path_bars([100, 110, 104, 110.03, 103])
    swings = detect_swings(bars, "pivot", AnalysisPrefs(pivot_left=2, pivot_right=2))
    highs = [s for s in swings if s.kind == "high"]
    assert [h.price for h in highs] == pytest.approx([110.5, 110.53])
    assert highs[1].equal is True and highs[1].label is None


def test_equal_tolerance_uses_atr_when_given() -> None:
    bars = path_bars([100, 110, 104, 110.03, 103])
    tight = AnalysisPrefs(pivot_left=2, pivot_right=2, equal_tolerance_atr=0.01)
    swings = detect_swings(bars, "pivot", tight, atr=constant(1.0, len(bars)))
    second = [s for s in swings if s.kind == "high"][1]
    # 0.03 apart with a 0.01 tolerance: a real higher high.
    assert second.label == "HH" and second.equal is False
    loose = AnalysisPrefs(pivot_left=2, pivot_right=2, equal_tolerance_atr=0.5)
    swings = detect_swings(bars, "pivot", loose, atr=constant(1.0, len(bars)))
    assert [s for s in swings if s.kind == "high"][1].equal is True


def test_label_swings_compares_with_the_previous_swing_of_the_same_kind() -> None:
    raw = [
        Swing(1, 10.0, "low", 1),
        Swing(2, 20.0, "high", 2),
        Swing(3, 9.0, "low", 3),
        Swing(4, 25.0, "high", 4),
    ]
    labelled = label_swings(raw, AnalysisPrefs(equal_tolerance_pct=0))
    assert [s.label for s in labelled] == [None, None, "LL", "HH"]


# Zigzag.

ZIG = [100, 110, 104, 115, 109, 120]


def test_zigzag_percent_threshold() -> None:
    bars = path_bars(ZIG)
    swings = detect_swings(bars, "zigzag", AnalysisPrefs(zigzag_mode="percent", zigzag_pct=4))
    assert _kinds(swings) == [("low", 0), ("high", 5), ("low", 10), ("high", 15), ("low", 20)]
    assert [s.label for s in swings] == [None, None, "HL", "HH", "HL"]
    # The run to 120 is still the running extreme: not a confirmed swing.
    assert all(s.index != 25 for s in swings)


def test_zigzag_larger_percent_gives_fewer_swings() -> None:
    bars = path_bars(ZIG)
    swings = detect_swings(bars, "zigzag", AnalysisPrefs(zigzag_mode="percent", zigzag_pct=10))
    assert _kinds(swings) == [("low", 0)]


def test_zigzag_atr_mode() -> None:
    bars = path_bars(ZIG)
    atr = constant(1.0, len(bars))
    swings = detect_swings(
        bars, "zigzag", AnalysisPrefs(zigzag_mode="atr", zigzag_atr_mult=4), atr=atr
    )
    assert _kinds(swings) == [("low", 0), ("high", 5), ("low", 10), ("high", 15), ("low", 20)]
    wide = detect_swings(
        bars, "zigzag", AnalysisPrefs(zigzag_mode="atr", zigzag_atr_mult=8), atr=atr
    )
    assert _kinds(wide) == [("low", 0)]


def test_zigzag_atr_warmup_gaps_are_back_filled() -> None:
    bars = path_bars(ZIG)
    atr: list[float | None] = [None] * 3 + [1.0] * (len(bars) - 3)
    prefs = AnalysisPrefs(zigzag_mode="atr", zigzag_atr_mult=4)
    assert detect_swings(bars, "zigzag", prefs, atr=atr) == detect_swings(
        bars, "zigzag", prefs, atr=constant(1.0, len(bars))
    )


def test_zigzag_atr_mode_needs_atr() -> None:
    with pytest.raises(ValueError, match="ATR"):
        detect_swings(path_bars(ZIG), "zigzag", AnalysisPrefs(zigzag_mode="atr"))


def test_zigzag_always_alternates() -> None:
    bars = path_bars([100, 103, 101, 108, 104, 112, 90, 95, 85, 99])
    swings = detect_swings(bars, "zigzag", AnalysisPrefs(zigzag_mode="percent", zigzag_pct=1))
    kinds = [s.kind for s in swings]
    assert kinds and all(a != b for a, b in itertools.pairwise(kinds))


# Gaps.

GAPPY = [
    (100, 101, 99, 100.5),
    (100.5, 102, 100, 101.5),
    (104, 105, 103.5, 104.5),  # gap up: low above the previous high
    (104.5, 106, 104, 105.5),
    (105.5, 107, 105, 106),
    (101, 101.5, 99, 100),  # gap down: high below the previous low
    (100, 100.5, 98, 99),
    (99, 102, 98.5, 101.5),
    (101.5, 103, 101, 102.5),
]


def test_pivots_across_price_gaps() -> None:
    swings = detect_swings(ohlc_bars(GAPPY), "pivot", AnalysisPrefs(pivot_left=2, pivot_right=2))
    assert [(s.kind, s.index, s.price) for s in swings] == [("high", 4, 107.0), ("low", 6, 98.0)]


def test_zigzag_confirms_a_reversal_on_the_gap_bar() -> None:
    swings = detect_swings(
        ohlc_bars(GAPPY), "zigzag", AnalysisPrefs(zigzag_mode="percent", zigzag_pct=3)
    )
    assert [(s.kind, s.index, s.price) for s in swings] == [
        ("low", 0, 99.0),
        ("high", 4, 107.0),
        ("low", 6, 98.0),
    ]


# Contract details.


def test_method_defaults_to_prefs_and_unknown_method_fails() -> None:
    bars = path_bars(UP_DOWN)
    prefs = AnalysisPrefs(swing_method="zigzag", zigzag_mode="percent", zigzag_pct=4)
    assert detect_swings(bars, None, prefs) == detect_swings(bars, "zigzag", prefs)
    with pytest.raises(ValueError, match="unknown swing method"):
        detect_swings(bars, "fractal", prefs)


def test_atr_length_must_match_bars() -> None:
    with pytest.raises(ValueError):
        detect_swings(path_bars(ZIG), "pivot", AnalysisPrefs(), atr=[1.0, 2.0])


def test_empty_and_tiny_series() -> None:
    assert detect_swings([], "pivot", AnalysisPrefs()) == []
    assert detect_swings([], "zigzag", AnalysisPrefs(zigzag_mode="percent")) == []
    assert detect_swings(path_bars([100, 101], legs=1), "pivot", AnalysisPrefs()) == []


def test_deterministic_and_json_safe() -> None:
    bars = path_bars(UP_DOWN)
    prefs = AnalysisPrefs(pivot_left=2, pivot_right=2)
    first = detect_swings(bars, "pivot", prefs)
    second = detect_swings([dict(b) for b in bars], "pivot", prefs)
    assert first == second
    payload = [s.to_dict(intraday=False) for s in first]
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    assert payload[0]["time"] == DAY0 + 5 * 86_400
    assert payload[0]["time_ist"] == "2026-01-10"


def test_intraday_labels_show_ist_time() -> None:
    start = DAY0 + 9 * HOUR + 15 * 60 - 5 * HOUR  # 09:15 IST minus five bars
    bars = path_bars(UP_DOWN, start=start, step=HOUR)
    swing = detect_swings(bars, "pivot", AnalysisPrefs(pivot_left=2, pivot_right=2))[0]
    assert swing.to_dict(intraday=True)["time_ist"] == "2026-01-05 09:15 IST"
