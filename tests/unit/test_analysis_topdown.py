"""Top-down: timeframe ordering incl. custom codes, alignment, conflicts, per-timeframe errors."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.services.analysis.models import TimeframeView
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.topdown import (
    align,
    order_timeframes,
    timeframe_seconds,
    top_down_summary,
)
from app.services.ohlcv_service import BarsRequestError
from tests.fixtures.analysis import HOUR, path_bars
from tests.fixtures.analysis.stubs import stub_deps

UP = [100, 110, 105, 115, 108, 120, 113]
DOWN = [120, 110, 115, 105, 112, 100, 107]


def _view(timeframe: str, state: str | None) -> TimeframeView:
    return TimeframeView(timeframe=timeframe, state=state)  # type: ignore[arg-type]


# Ordering.


def test_timeframe_seconds_covers_broker_and_custom_codes() -> None:
    assert timeframe_seconds("1h") == timeframe_seconds("1H") == 3600
    assert timeframe_seconds("75m") == 4500
    assert timeframe_seconds("2D") == 2 * 86_400
    assert timeframe_seconds("Q") > timeframe_seconds("M") > timeframe_seconds("W")
    for bad in ("", "h", "0m", "5x", "1.5h"):
        with pytest.raises(ValueError):
            timeframe_seconds(bad)


def test_order_is_longest_first_whatever_the_saved_order() -> None:
    assert order_timeframes(["1h", "D", "M", "W"]) == ["M", "W", "D", "1h"]
    assert order_timeframes(["75m", "2h", "Q", "2D", "D", "1h", "M", "W"]) == [
        "Q",
        "M",
        "W",
        "2D",
        "D",
        "2h",
        "75m",
        "1h",
    ]
    assert order_timeframes(["D", "D", " W "]) == ["W", "D"]


# Alignment and conflicts.


def test_all_up_is_aligned_up() -> None:
    views = [_view(tf, "uptrend") for tf in ("M", "W", "D", "1h")]
    alignment, conflicts = align(views)
    assert alignment == "aligned_up" and conflicts == []


def test_all_down_is_aligned_down() -> None:
    alignment, conflicts = align([_view(tf, "downtrend") for tf in ("M", "W", "D", "1h")])
    assert alignment == "aligned_down" and conflicts == []


def test_opposite_and_pause_conflicts_between_adjacent_timeframes() -> None:
    views = [
        _view("M", "uptrend"),
        _view("W", "uptrend"),
        _view("D", "sideways"),
        _view("1h", "downtrend"),
    ]
    alignment, conflicts = align(views)
    assert alignment == "mixed"
    assert [(c.higher, c.lower, c.kind) for c in conflicts] == [
        ("W", "D", "pause"),
        ("D", "1h", "pause"),
    ]
    alignment, conflicts = align([_view("D", "uptrend"), _view("1h", "downtrend")])
    assert [(c.kind, c.text) for c in conflicts] == [
        ("opposite", "D is in an uptrend while 1h is in a downtrend")
    ]


def test_a_failed_timeframe_makes_the_alignment_mixed() -> None:
    # Two of three agreeing is not "aligned": the missing one was not checked.
    views = [_view("M", "uptrend"), _view("W", None), _view("D", "uptrend")]
    assert align(views) == ("mixed", [])
    assert align([_view("M", None)]) == ("mixed", [])
    assert align([]) == ("mixed", [])


def test_no_conflict_is_reported_across_a_missing_timeframe() -> None:
    # M and D are not neighbours in the stack (W sits between them).
    views = [_view("M", "uptrend"), _view("W", None), _view("D", "downtrend")]
    assert align(views) == ("mixed", [])


def test_sideways_everywhere_is_mixed() -> None:
    assert align([_view("W", "sideways"), _view("D", "sideways")]) == ("mixed", [])


# The async summary over stubbed bars and indicators.


def _series(down_tf: str = "1h") -> dict[str, list[dict[str, object]]]:
    series: dict[str, list[dict[str, object]]] = {}
    for tf in ("M", "W", "D", "2h", "1h"):
        turns = DOWN if tf == down_tf else UP
        series[tf] = path_bars(turns, step=HOUR if tf.endswith("h") else 86_400)
    return series


def test_top_down_summary_with_a_custom_timeframe_and_a_conflict() -> None:
    deps, ohlcv, indicators = stub_deps(_series())
    ohlcv.failures["3D"] = BarsRequestError("3D is not an available timeframe")
    summary = asyncio.run(
        top_down_summary(
            "reliance",
            "nse",
            ["1h", "D", "M", "W", "2h", "3D"],
            None,
            deps=deps,
            prefs=AnalysisPrefs(),
        )
    )
    assert [v.timeframe for v in summary.per_timeframe] == ["M", "W", "3D", "D", "2h", "1h"]
    states = {v.timeframe: v.state for v in summary.per_timeframe}
    assert states == {
        "M": "uptrend",
        "W": "uptrend",
        "3D": None,
        "D": "uptrend",
        "2h": "uptrend",
        "1h": "downtrend",
    }
    failed = summary.per_timeframe[2]
    assert failed.error == {
        "error_type": "invalid_request",
        "message": "3D is not an available timeframe",
    }
    assert summary.alignment == "mixed"
    assert [(c.higher, c.lower, c.kind) for c in summary.conflicts] == [("2h", "1h", "opposite")]
    # Each timeframe asked for the newest topdown_bars bars.
    assert {c["warmup_bars"] for c in ohlcv.calls} == {AnalysisPrefs().topdown_bars}
    # ATR and ADX came from the indicator service with the prefs' periods.
    assert {(c["name"], c["params"]["period"]) for c in indicators.calls} == {
        ("atr", 14),
        ("adx", 14),
    }

    payload = summary.to_dict()
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    assert payload["symbol"] == "RELIANCE" and payload["exchange"] == "NSE"
    view = payload["per_timeframe"][0]
    assert view["strength"] == "moderate" and view["adx"] == 30.0
    assert view["last_time_ist"] == "2026-02-04"
    assert payload["per_timeframe"][-1]["last_time_ist"].endswith(" IST")


def test_top_down_aligned_up_on_the_default_stack() -> None:
    deps, _, _ = stub_deps(_series(down_tf="none"))
    summary = asyncio.run(top_down_summary("INFY", "NSE", ["M", "W", "D", "1h"], None, deps=deps))
    assert summary.alignment == "aligned_up" and summary.conflicts == ()


def test_top_down_uses_prefs_for_the_tools() -> None:
    deps, _, _ = stub_deps(_series(down_tf="none"))
    # Pivot strength 6 on 5-bar legs finds no swings: everything is sideways.
    prefs = AnalysisPrefs(pivot_left=6, pivot_right=6)
    summary = asyncio.run(top_down_summary("INFY", "NSE", ["W", "D"], None, deps=deps, prefs=prefs))
    assert {v.state for v in summary.per_timeframe} == {"sideways"}
    assert summary.per_timeframe[0].evidence[0].code == "insufficient_swings"


def test_top_down_reports_a_timeframe_without_bars() -> None:
    deps, _, _ = stub_deps({"D": path_bars(UP)})
    summary = asyncio.run(top_down_summary("INFY", "NSE", ["W", "D"], None, deps=deps))
    by_tf = {v.timeframe: v for v in summary.per_timeframe}
    assert by_tf["W"].state is None and by_tf["W"].error is not None
    assert by_tf["W"].error["error_type"] == "no_data"
    assert by_tf["D"].state == "uptrend"
    # Partial: never "aligned" when part of the stack was not checked.
    assert summary.alignment == "mixed"
    assert summary.analysed == ("D",) and summary.missing == ("W",)
    assert summary.analysed_alignment == "aligned_up"
    payload = summary.to_dict()
    assert payload["partial"] is True
    assert payload["analysed"] == ["D"] and payload["missing"] == ["W"]
    assert [w["code"] for w in payload["warnings"]] == ["topdown_partial"]


def test_full_stack_is_not_partial() -> None:
    deps, _, _ = stub_deps(_series(down_tf="none"))
    payload = asyncio.run(
        top_down_summary("INFY", "NSE", ["W", "D"], None, deps=deps)
    ).to_dict()
    assert payload["partial"] is False and payload["missing"] == []
    assert payload["analysed"] == ["W", "D"] and "warnings" not in payload


def test_an_unrecognised_code_is_a_view_error_not_a_failed_summary() -> None:
    deps, _, _ = stub_deps(_series(down_tf="none"))
    summary = asyncio.run(
        top_down_summary("INFY", "NSE", ["M", "W", "D", "1d"], None, deps=deps)
    )
    assert [v.timeframe for v in summary.per_timeframe] == ["M", "W", "D", "1d"]
    bad = summary.per_timeframe[-1]
    assert bad.state is None and bad.error is not None
    assert bad.error["error_type"] == "invalid_timeframe"
    assert {v.timeframe: v.state for v in summary.per_timeframe[:3]} == {
        "M": "uptrend",
        "W": "uptrend",
        "D": "uptrend",
    }
    assert summary.missing == ("1d",) and summary.alignment == "mixed"


def test_top_down_empty_stack_is_refused() -> None:
    deps, _, _ = stub_deps({"D": path_bars(UP)})
    with pytest.raises(ValueError):
        asyncio.run(top_down_summary("INFY", "NSE", [], None, deps=deps))


def test_top_down_is_deterministic() -> None:
    deps, _, _ = stub_deps(_series())
    first = asyncio.run(top_down_summary("X", "NSE", ["M", "D", "1h"], None, deps=deps)).to_dict()
    second = asyncio.run(top_down_summary("X", "NSE", ["1h", "M", "D"], None, deps=deps)).to_dict()
    assert first == second
