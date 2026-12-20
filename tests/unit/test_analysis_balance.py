"""Balance zones: ATR and percent heights, min bars, touch counting, breakouts, merging."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from app.services.analysis.balance import detect_balance_zones
from app.services.analysis.prefs import AnalysisPrefs
from tests.fixtures.analysis import DAY, DAY0, constant, ohlc_bars

# Height 4.5 ATR with ATR fixed at 1.0: a 4-point range fits, a 6-point one does not.
BASE = AnalysisPrefs(balance_max_height_atr=4.5)

Row = tuple[float, float, float, float]


def trend_in(count: int = 10, start: float = 80.0) -> list[Row]:
    """Rising bars two points apart: never a zone."""
    return [
        (start + 2 * i, start + 2 * i + 0.5, start + 2 * i - 0.5, start + 2 * i + 0.3)
        for i in range(count)
    ]


def box(count: int, top: float, bottom: float) -> list[Row]:
    """Bars alternating between touching the top and touching the bottom."""
    rows: list[Row] = []
    for i in range(count):
        if i % 2 == 0:
            rows.append((top - 1.5, top, bottom + 1, top - 1.5))
        else:
            rows.append((bottom + 1.5, top - 1, bottom, bottom + 1.5))
    return rows


BREAK_UP: list[Row] = [(104, 108, 104, 107), (107, 111, 106, 110), (110, 114, 109, 113)]
BREAK_DOWN: list[Row] = [(100, 100.5, 96, 97), (97, 97.5, 93, 94), (94, 94.5, 90, 91)]


def _zones(rows: list[Row], prefs: AnalysisPrefs = BASE, atr: float | None = 1.0) -> list[Any]:
    bars = ohlc_bars(rows)
    return detect_balance_zones(bars, prefs, None if atr is None else constant(atr, len(bars)))


def test_zone_with_touches_and_upside_breakout() -> None:
    zones = _zones(trend_in() + box(12, 104, 100) + BREAK_UP)
    assert len(zones) == 1
    zone = zones[0]
    assert (zone.start_index, zone.end_index, zone.bars) == (10, 21, 12)
    assert (zone.high, zone.low) == (104.0, 100.0)
    assert (zone.touches_high, zone.touches_low) == (6, 6)
    assert zone.broken == "up"
    assert zone.broken_time == DAY0 + 22 * DAY
    assert zone.start_time == DAY0 + 10 * DAY and zone.end_time == DAY0 + 21 * DAY


def test_downside_breakout() -> None:
    zone = _zones(trend_in() + box(12, 104, 100) + BREAK_DOWN)[0]
    assert zone.broken == "down"
    assert zone.broken_time == DAY0 + 22 * DAY


def test_zone_running_to_the_last_bar_is_not_broken() -> None:
    zone = _zones(trend_in() + box(12, 104, 100))[0]
    assert zone.broken is None and zone.broken_time is None
    assert zone.end_index == 21


def test_break_buffer_in_atr() -> None:
    # A wide bar ends the zone, closing 0.5 above its high; a 1 ATR buffer
    # makes that close (and the next one) not a breakout.
    rows = trend_in() + box(12, 104, 100) + [(103, 109, 103, 104.5), (104.5, 105, 104, 104.6)]
    assert _zones(rows)[0].broken == "up"
    buffered = _zones(rows, BASE.model_copy(update={"balance_break_buffer_atr": 1.0}))
    assert buffered[0].broken is None


def test_min_bars() -> None:
    rows = trend_in() + box(12, 104, 100) + BREAK_UP
    assert _zones(rows, BASE.model_copy(update={"balance_min_bars": 13})) == []
    assert len(_zones(rows, BASE.model_copy(update={"balance_min_bars": 12}))) == 1


def test_touch_tolerance_in_atr() -> None:
    rows = trend_in() + box(12, 104, 100) + BREAK_UP
    # 0.5 ATR: the bars 1 below the top (or above the bottom) are not touches.
    tight = BASE.model_copy(update={"balance_touch_tolerance_atr": 0.5})
    zone = _zones(rows, tight)[0]
    assert (zone.touches_high, zone.touches_low) == (6, 6)
    # 1.5 ATR: every bar is near both edges, but each bar also trades from one
    # edge to the other, so the visits repeat rather than merge into one.
    loose = BASE.model_copy(update={"balance_touch_tolerance_atr": 1.5})
    zone = _zones(rows, loose)[0]
    assert (zone.touches_high, zone.touches_low) == (6, 6)


def _hug_top(wiggle: float | None = None) -> list[Row]:
    """A 10-bar zone: 4 bars at the bottom, then 6 narrow bars hugging the top."""
    rows: list[Row] = [(101.0, 101.5, 100.0, 100.5), (100.5, 101.0, 100.0, 100.8)] * 2
    top = [(103.8, 104.0, 103.6, 103.9)] * 6
    if wiggle is not None:
        # One bar dips its high just past the touch tolerance (0.25 ATR).
        top[3] = (103.8, 104.0 - wiggle, 103.6, 103.7)
    return rows + top + [(103.0, 103.5, 100.1, 100.4), (100.4, 101.0, 100.0, 100.5)]


def test_bars_hugging_an_edge_are_one_visit() -> None:
    prefs = BASE.model_copy(update={"balance_min_touches": 1})
    zone = _zones(trend_in() + _hug_top(), prefs)[0]
    assert zone.touches_high == 1  # six bars at the top are one visit
    # A wiggle of 0.3 ATR (just past the 0.25 tolerance) does not trade away
    # from the edge by the 0.5 ATR reset, so it does not start a new visit.
    wiggled = _zones(trend_in() + _hug_top(0.3), prefs)[0]
    assert (wiggled.touches_high, wiggled.touches_low) == (zone.touches_high, zone.touches_low)


def test_flat_range_with_every_bar_at_the_top_is_a_zone() -> None:
    # ATR 3 (tolerance 0.75): highs alternate 101.0 / 101.5, lows 95.0 to 95.8.
    # Every bar touches the top; a top-to-bottom bar re-arms the edge, so the
    # range counts repeated visits and is accepted.
    highs = [101.0, 101.5] * 6
    lows = [95.0, 95.4, 95.8, 95.2, 95.6, 95.0, 95.3, 95.7, 95.1, 95.5, 95.8, 95.2]
    prefs = AnalysisPrefs(balance_min_bars=8)

    def zone_of(changed: int | None) -> Any:
        hs = list(highs)
        if changed is not None:
            hs[changed] = 100.7  # a one-bar wiggle just outside the tolerance
        rows = [(98.0, h, lo, 98.0) for h, lo in zip(hs, lows, strict=True)]
        found = _zones(rows, prefs, atr=3.0)
        assert len(found) == 1
        return found[0]

    zone = zone_of(None)
    assert zone.bars == 12 and min(zone.touches_high, zone.touches_low) >= 2
    for k in (4, 5, 6):
        wiggled = zone_of(k)
        assert (wiggled.touches_high, wiggled.touches_low) == (
            zone.touches_high,
            zone.touches_low,
        )


def test_touch_reset_comes_from_the_prefs() -> None:
    rows = trend_in() + _hug_top()
    prefs = BASE.model_copy(update={"balance_min_touches": 1})
    assert _zones(rows, prefs)[0].touches_high == 1
    # A reset no wider than the tolerance: each hugging bar re-arms the edge.
    short = prefs.model_copy(update={"balance_touch_reset_atr": 0.1})
    assert _zones(rows, short)[0].touches_high > 1
    assert "balance_touch_reset_atr" in AnalysisPrefs.model_fields
    assert "balance_touch_reset_pct" in AnalysisPrefs.model_fields


def test_balance_uses_percent_before_the_atr_warm_up() -> None:
    # No ATR on the first bars: their height limit is the percent setting,
    # not an ATR value from later bars.
    rows = box(12, 104, 100)
    bars = ohlc_bars(rows)
    big_later = [None] * 6 + [10.0] * 6
    prefs = BASE.model_copy(update={"balance_max_range_pct": 1.0})
    zones = detect_balance_zones(bars, prefs, big_later)
    # A 4-point range is 4 % of 100: too tall for 1 %, so no zone starts at 0.
    assert all(z.start_index >= 6 for z in zones)


def test_min_touches() -> None:
    rows = trend_in() + box(12, 104, 100) + BREAK_UP
    assert _zones(rows, BASE.model_copy(update={"balance_min_touches": 7})) == []
    assert len(_zones(rows, BASE.model_copy(update={"balance_min_touches": 6}))) == 1


def test_trending_series_has_no_zone() -> None:
    assert _zones(trend_in(40)) == []


# Merging.

TWO_BOXES = box(10, 104, 100) + box(10, 106, 102)


def test_overlapping_zones_merge() -> None:
    zones = _zones(TWO_BOXES)
    assert len(zones) == 1
    zone = zones[0]
    assert (zone.start_index, zone.end_index) == (0, 19)
    assert (zone.high, zone.low) == (106.0, 100.0)
    assert (zone.touches_high, zone.touches_low) == (5, 5)


def test_merge_off_keeps_separate_zones() -> None:
    zones = _zones(TWO_BOXES, BASE.model_copy(update={"balance_merge": False}))
    assert [(z.start_index, z.end_index) for z in zones] == [(0, 9), (10, 19)]
    assert [(z.high, z.low) for z in zones] == [(104.0, 100.0), (106.0, 102.0)]


def test_merge_respects_the_height_factor() -> None:
    strict = BASE.model_copy(update={"balance_merge_max_height_factor": 1.0})
    assert [(z.start_index, z.end_index) for z in _zones(TWO_BOXES, strict)] == [(0, 9), (10, 19)]


def test_merge_needs_price_overlap() -> None:
    apart = box(10, 104, 100) + box(10, 110, 106)
    zones = _zones(apart, BASE.model_copy(update={"balance_merge_max_height_factor": 5.0}))
    assert len(zones) == 2


# Modes, limits, contract.


def test_percent_mode_without_atr() -> None:
    rows = trend_in() + box(12, 104, 100) + BREAK_UP
    prefs = AnalysisPrefs(balance_mode="percent", balance_max_range_pct=4.5)
    zone = _zones(rows, prefs, atr=None)[0]
    assert (zone.start_index, zone.end_index, zone.touches_high, zone.touches_low) == (10, 21, 6, 6)


def test_atr_mode_needs_atr() -> None:
    with pytest.raises(ValueError, match="ATR"):
        _zones(box(12, 104, 100), BASE, atr=None)


def test_atr_length_must_match() -> None:
    with pytest.raises(ValueError):
        detect_balance_zones(ohlc_bars(box(12, 104, 100)), BASE, [1.0])


def test_max_zones_keeps_the_newest() -> None:
    rows = (
        box(10, 104, 100)
        + trend_in(6, 110)
        + box(10, 134, 130)
        + trend_in(6, 140)
        + box(10, 164, 160)
    )
    prefs = BASE.model_copy(update={"balance_max_zones": 2})
    zones = _zones(rows, prefs)
    assert [z.low for z in zones] == [130.0, 160.0]
    assert len(_zones(rows)) == 3


def test_flat_series_is_fast_and_is_one_zone() -> None:
    rows = [(100.0, 101.0, 99.0, 100.0)] * 5000
    started = time.perf_counter()
    zones = _zones(rows)
    assert time.perf_counter() - started < 5
    # The tightest possible balance: accepted, every other bar a new visit.
    assert len(zones) == 1 and zones[0].bars == 5000
    assert (zones[0].touches_high, zones[0].touches_low) == (2500, 2500)


def test_short_series() -> None:
    assert _zones(box(3, 104, 100)) == []


def test_json_safe_and_deterministic() -> None:
    rows = trend_in() + box(12, 104, 100) + BREAK_UP
    first = [z.to_dict(intraday=False) for z in _zones(rows)]
    second = [z.to_dict(intraday=False) for z in _zones(list(rows))]
    assert first == second
    assert json.loads(json.dumps(first, allow_nan=False)) == first
    assert first[0]["mid"] == 102.0 and first[0]["height"] == 4.0
    assert first[0]["start_time_ist"] == "2026-01-15"
    assert first[0]["broken_time_ist"] == "2026-01-27"
