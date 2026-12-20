"""Trend classification: structure states, structure breaks, ADX strength and evidence."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.swings import detect_swings
from app.services.analysis.trend import classify_trend, grade_strength
from tests.fixtures.analysis import path_bars

PREFS = AnalysisPrefs(pivot_left=2, pivot_right=2)

UP = [100, 110, 105, 115, 108, 120, 113]
DOWN = [120, 110, 115, 105, 112, 100, 107]
UP_THEN_BREAK = [100, 110, 105, 115, 108, 120, 104]
NARROWING = [100, 120, 105, 115, 108, 112, 110]
BROADENING = [100, 110, 104, 115, 100, 120, 110]
EQUAL_HIGHS = [100, 110, 104, 110.02, 106, 108]


def _classify(turns: list[float], prefs: AnalysisPrefs = PREFS, adx: Any = None) -> Any:
    bars = path_bars(turns)
    swings = detect_swings(bars, "pivot", prefs)
    return classify_trend(bars, swings, prefs, adx=adx)


def _codes(result: Any) -> list[str]:
    return [e.code for e in result.evidence]


def test_uptrend_from_higher_high_and_higher_low() -> None:
    result = _classify(UP)
    assert result.state == "uptrend"
    assert {"higher_high", "higher_low"} <= set(_codes(result))
    assert result.last_close == 113.0
    assert [s.label for s in result.last_swings] == [None, "HH", "HL", "HH"]


def test_downtrend_from_lower_high_and_lower_low() -> None:
    result = _classify(DOWN)
    assert result.state == "downtrend"
    assert {"lower_high", "lower_low"} <= set(_codes(result))


def test_close_below_last_higher_low_breaks_the_uptrend() -> None:
    result = _classify(UP_THEN_BREAK)
    assert result.state == "sideways"
    assert "structure_break_down" in _codes(result)
    unchecked = _classify(
        UP_THEN_BREAK, AnalysisPrefs(pivot_left=2, pivot_right=2, trend_break_check=False)
    )
    assert unchecked.state == "uptrend"


def test_close_above_last_lower_high_breaks_the_downtrend() -> None:
    result = _classify([120, 110, 115, 105, 112, 100, 116])
    assert result.state == "sideways"
    assert "structure_break_up" in _codes(result)


@pytest.mark.parametrize(
    ("turns", "code"),
    [(NARROWING, "narrowing"), (BROADENING, "broadening"), (EQUAL_HIGHS, "equal_highs")],
)
def test_sideways_structures(turns: list[float], code: str) -> None:
    result = _classify(turns)
    assert result.state == "sideways"
    assert code in _codes(result)


def test_too_few_swings_is_sideways_with_a_reason() -> None:
    result = _classify([100, 110, 105])
    assert result.state == "sideways"
    assert _codes(result)[0] == "insufficient_swings"
    assert result.evidence[0].values == {"highs": 1, "lows": 0}


def test_empty_bars() -> None:
    result = classify_trend([], [], PREFS)
    assert result.state == "sideways" and result.last_close is None


# ADX strength.


@pytest.mark.parametrize(
    ("adx", "strength"),
    [(45.0, "strong"), (40.0, "strong"), (25.0, "moderate"), (20.0, "moderate"), (10.0, "weak")],
)
def test_adx_grades_strength(adx: float, strength: str) -> None:
    result = _classify(UP, adx={"adx": adx, "plus_di": 30.0, "minus_di": 10.0})
    assert result.state == "uptrend"
    assert result.strength == strength
    assert "adx" in _codes(result)


def test_strength_thresholds_come_from_prefs() -> None:
    prefs = AnalysisPrefs(
        pivot_left=2, pivot_right=2, adx_trend_threshold=30, adx_strong_threshold=50
    )
    assert _classify(UP, prefs, adx={"adx": 25.0}).strength == "weak"
    assert _classify(UP, prefs, adx={"adx": 45.0}).strength == "moderate"
    assert grade_strength(None, prefs) == "unknown"


def test_adx_never_changes_the_state() -> None:
    assert _classify(UP, adx={"adx": 5.0}).state == "uptrend"
    assert _classify(NARROWING, adx={"adx": 60.0}).state == "sideways"


def test_missing_or_nan_adx_is_unknown_strength() -> None:
    assert _classify(UP).strength == "unknown"
    result = _classify(UP, adx={"adx": math.nan, "plus_di": None, "minus_di": math.inf})
    assert result.strength == "unknown"
    payload = result.to_dict(intraday=False)
    assert payload["adx"] is None and payload["minus_di"] is None
    json.dumps(payload, allow_nan=False)


def test_di_disagreement_is_evidence() -> None:
    result = _classify(UP, adx={"adx": 30.0, "plus_di": 10.0, "minus_di": 30.0})
    assert "di_disagrees" in _codes(result)
    result = _classify(DOWN, adx={"adx": 30.0, "plus_di": 30.0, "minus_di": 10.0})
    assert "di_disagrees" in _codes(result)
    agreeing = _classify(UP, adx={"adx": 30.0, "plus_di": 30.0, "minus_di": 10.0})
    assert "di_disagrees" not in _codes(agreeing)


def test_directional_adx_without_structure_is_flagged() -> None:
    result = _classify(NARROWING, adx={"adx": 30.0})
    assert "adx_without_structure" in _codes(result)


def test_result_is_json_safe_and_deterministic() -> None:
    adx = {"adx": 27.123456, "plus_di": 22.0, "minus_di": 12.5}
    first = _classify(UP, adx=adx).to_dict(intraday=False)
    second = _classify(UP, adx=adx).to_dict(intraday=False)
    assert first == second
    assert json.loads(json.dumps(first, allow_nan=False)) == first
    assert first["adx"] == 27.12
    assert first["evidence"][0]["code"] == "higher_high"
    assert {"price", "time", "previous_price", "previous_time"} <= set(first["evidence"][0])
    assert all("time_ist" in s for s in first["last_swings"])
