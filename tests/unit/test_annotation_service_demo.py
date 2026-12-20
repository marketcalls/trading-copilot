"""The deterministic detectors behind the "Demo proposals" action."""

from __future__ import annotations

from typing import Any

from app.services.chart.chart_settings import DemoSettings
from app.services.chart.demo import build_proposals, find_balance, find_pivots, label_swings


def _bars(highs: list[float], lows: list[float] | None = None) -> list[dict[str, Any]]:
    lows = lows or [h - 2 for h in highs]
    return [
        {"time": 1000 * (i + 1), "high": h, "low": lo, "open": lo, "close": h}
        for i, (h, lo) in enumerate(zip(highs, lows, strict=True))
    ]


def test_pivots_need_left_and_right_confirmation() -> None:
    bars = _bars([1, 2, 5, 3, 2, 6, 7, 4, 3, 2])
    highs = [p for p in find_pivots(bars, 2, 2) if p.kind == "high"]
    assert [(p.index, p.price) for p in highs] == [(2, 5), (6, 7)]
    # The newest bars cannot be confirmed yet.
    assert all(p.index <= len(bars) - 3 for p in find_pivots(bars, 2, 2))


def test_swing_labels() -> None:
    bars = _bars(
        [5, 6, 10, 6, 5, 6, 12, 6, 5, 6, 11, 6, 5],
        [3, 2, 6, 1, 2, 4, 9, 4, 3, 4, 8, 4, 3],
    )
    labelled = [(p.index, label) for p, label in label_swings(find_pivots(bars, 1, 1))]
    assert labelled == [(1, "SL"), (2, "SH"), (3, "LL"), (6, "HH"), (8, "HL"), (10, "LH")]


def test_balance_range_is_the_most_recent_tight_run() -> None:
    trend = [100 + i * 5 for i in range(10)]
    flat = [150.5, 151, 150.8, 151.2, 150.6, 151.1, 150.9, 151.0]
    bars = _bars(trend + flat, [h - 1 for h in trend + flat])
    found = find_balance(bars, 6, 1.5)
    assert found is not None
    first, last = found
    assert last == len(bars) - 1 and first >= 9
    assert find_balance(bars[:5], 6, 1.5) is None
    assert find_balance(_bars(trend), 6, 0.1) is None


def test_build_proposals_uses_only_bar_values() -> None:
    from tests.fixtures.indicator_fakes import daily_bars

    bars = daily_bars(150)
    items, evidence = build_proposals(bars, "D", DemoSettings())
    values = {(b["time"], b["high"]) for b in bars} | {(b["time"], b["low"]) for b in bars}
    for item in items:
        if item["tool"] == "zone":
            continue  # zone edges are the window's extremes, checked below
        for point in item["points"]:
            assert (point["time"], point["price"]) in values
    for zone in (i for i in items if i["tool"] == "zone"):
        start, end = (p["time"] for p in zone["points"])
        window = [b for b in bars if start <= b["time"] <= end]
        assert zone["points"][0]["price"] == max(b["high"] for b in window)
        assert zone["points"][1]["price"] == min(b["low"] for b in window)
    assert evidence["bars"] == 150 and evidence["params"]["pivot_left"] == 3
    swings = [i for i in items if i["tool"] == "swing"]
    assert all(i["visible_on"] == ["D"] for i in swings)


def test_no_swing_markers_when_disabled() -> None:
    from tests.fixtures.indicator_fakes import daily_bars

    items, _ = build_proposals(daily_bars(150), "D", DemoSettings(max_swing_markers=0))
    assert not [i for i in items if i["tool"] == "swing"]
