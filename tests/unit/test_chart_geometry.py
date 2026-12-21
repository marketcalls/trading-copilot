"""Anchor validation: real bar times, tick snapping, price tolerance, human snapping."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.db.repositories import settings as settings_repo
from app.services.chart import chart_settings
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.errors import ChartValidationError, GeometryError
from app.services.chart.geometry import (
    BarSeries,
    parse_points,
    price_tolerance,
    snap_human_points,
    snap_to_tick,
    tick_decimals,
    time_label,
    validate_proposal,
)
from tests.fixtures.indicator_fakes import daily_bars

DEFAULTS = ChartTolerances()


def _bar(ts: int, low: float, high: float, close: float | None = None) -> dict[str, Any]:
    close = (low + high) / 2 if close is None else close
    return {"time": ts, "open": close, "high": high, "low": low, "close": close}


def _ist(day: date, hh: int, mm: int) -> int:
    return int(datetime.combine(day, time(hh, mm), tzinfo=exchanges.IST).timestamp())


# Ticks.


@pytest.mark.parametrize(
    ("price", "tick", "expected"),
    [
        (101.03, 0.05, 101.05),
        (101.024, 0.05, 101.0),
        (101.025, 0.05, 101.05),  # half rounds away from zero
        (0.1 + 0.2, 0.05, 0.3),
        (83.12345, 0.0025, 83.1225),
        (83.12375, 0.0025, 83.125),
        (1.00126, 0.0025, 1.0025),
        (2501.4, 1.0, 2501.0),
        (2501.5, 1.0, 2502.0),
        (19999.99, 0.05, 20000.0),
        (123.456, 0.01, 123.46),
    ],
)
def test_snap_to_tick(price: float, tick: float, expected: float) -> None:
    snapped = snap_to_tick(price, tick)
    assert snapped == expected
    # The result is an exact multiple when written in decimal.
    assert repr(snapped) == repr(expected)


@pytest.mark.parametrize(("tick", "decimals"), [(0.05, 2), (0.0025, 4), (1.0, 0), (0.5, 1)])
def test_tick_decimals(tick: float, decimals: int) -> None:
    assert tick_decimals(tick) == decimals


@pytest.mark.parametrize("tick", [0.0, -0.05, float("nan")])
def test_bad_tick_is_refused(tick: float) -> None:
    with pytest.raises(ChartValidationError):
        snap_to_tick(100.0, tick)


def test_price_tolerance_takes_the_larger_of_ticks_and_percent() -> None:
    assert price_tolerance(1000.0, 0.05, 0.25, 2) == pytest.approx(2.5)
    assert price_tolerance(10.0, 0.05, 0.25, 2) == pytest.approx(0.1)


# Bar series.


def test_nearest_times_are_closest_first() -> None:
    series = BarSeries([_bar(t, 1, 2) for t in (100, 200, 300, 400)])
    assert series.nearest_times(260, 3) == [300, 200, 400]
    assert series.nearest_times(10, 2) == [100, 200]
    assert series.nearest_times(999, 2) == [400, 300]
    assert series.nearest_index(250) == 1  # a tie goes to the earlier bar
    assert BarSeries([]).nearest_times(5, 3) == []


# Point parsing.


@pytest.mark.parametrize(
    "points",
    [
        "not a list",
        [{"time": 1, "price": 1}, {"time": 2, "price": 2}],  # hline takes one point
        [{"time": True, "price": 10}],
        [{"time": 1_700_000_000.5, "price": 10}],
        [{"time": 1_700_000_000, "price": float("nan")}],
        [{"time": 1_700_000_000, "price": "10"}],
        [{"time": 1_700_000_000, "price": -1}],
        [{"time": 1_700_000_000}],
        [{"time": -5, "price": 10}],
        [{"time": 9_999_999_999, "price": 10}],
        [["time", 1]],
    ],
)
def test_malformed_points_are_rejected(points: Any) -> None:
    with pytest.raises(ChartValidationError):
        parse_points("hline", points)


def test_unknown_proposer_price_source_falls_back_to_tool() -> None:
    (point,) = parse_points("hline", [{"time": 10, "price": 1.0, "price_source": "snapped"}])
    assert point.source == "tool"
    (image,) = parse_points(
        "hline", [{"time": 10, "price": 1.0, "price_source": "estimated_image"}]
    )
    assert image.source == "estimated_image"


# Bar existence.


def test_daily_time_must_be_the_ist_midnight_stamp_not_utc_midnight() -> None:
    bars = daily_bars(30)
    series = BarSeries(bars)
    target = bars[10]
    day = exchanges.ist_date(target["time"])
    utc_midnight = int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())
    assert utc_midnight - target["time"] == 5 * 3600 + 1800  # IST is UTC+05:30

    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "hline",
            "support",
            [{"time": utc_midnight, "price": target["low"]}],
            series,
            0.05,
            DEFAULTS,
        )
    hints = info.value.hints
    assert hints["nearest_bar_times"][0]["time"] == target["time"]
    assert hints["nearest_bar_times"][0]["label"] == day.isoformat()
    assert len(hints["nearest_bar_times"]) == DEFAULTS.hint_count
    assert hints["requested"]["time"] == utc_midnight

    (point,) = validate_proposal(
        "hline",
        "support",
        [{"time": target["time"], "price": target["low"]}],
        series,
        0.05,
        DEFAULTS,
    )
    assert point["time"] == target["time"]


def test_hint_count_comes_from_settings() -> None:
    series = BarSeries(daily_bars(30))
    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "hline",
            "level",
            [{"time": series.times[5] + 60, "price": 1000.0}],
            series,
            0.05,
            ChartTolerances(hint_count=5),
        )
    assert len(info.value.hints["nearest_bar_times"]) == 5


def test_custom_75m_bars_are_session_anchored_times() -> None:
    day = date(2026, 12, 16)
    stamps = [_ist(day, h, m) for h, m in ((9, 15), (10, 30), (11, 45), (13, 0), (14, 15))]
    series = BarSeries([_bar(t, 100.0, 101.0) for t in stamps])
    ok = validate_proposal(
        "trendline",
        "trend_up",
        [{"time": stamps[0], "price": 100.0}, {"time": stamps[3], "price": 101.0}],
        series,
        0.05,
        DEFAULTS,
    )
    assert [p["time"] for p in ok] == [stamps[0], stamps[3]]

    # 10:15 would be a bar on an epoch-aligned grid, not on the session grid.
    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "hline", "level", [{"time": _ist(day, 10, 15), "price": 100.5}], series, 0.05, DEFAULTS
        )
    labels = [h["label"] for h in info.value.hints["nearest_bar_times"]]
    assert labels[0] == "2026-12-16 10:30 IST"
    assert time_label(stamps[0]) == "2026-12-16 09:15 IST"


def test_no_bars_near_the_time() -> None:
    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "hline", "level", [{"time": 1_700_000_000, "price": 1.0}], BarSeries([]), 0.05, DEFAULTS
        )
    assert info.value.hints["nearest_bar_times"] == []


# Prices.


def _series() -> BarSeries:
    return BarSeries(
        [
            _bar(1000, 99.0, 101.0, 100.0),
            _bar(2000, 100.0, 104.0, 103.0),
            _bar(3000, 102.0, 106.0, 105.0),
        ]
    )


def test_price_is_snapped_and_marked() -> None:
    (point,) = validate_proposal(
        "hline", "resistance", [{"time": 2000, "price": 104.03}], _series(), 0.05, DEFAULTS
    )
    assert point == {"time": 2000, "price": 104.05, "price_source": "snapped"}
    (exact,) = validate_proposal(
        "hline", "resistance", [{"time": 2000, "price": 104.0}], _series(), 0.05, DEFAULTS
    )
    assert exact["price_source"] == "tool"


def test_an_exact_historical_close_is_not_moved_to_todays_coarser_tick() -> None:
    """Acceptance fix D4: SBIN's weekly close 569.55 was stored as 569.6 on a 0.1 tick."""
    bars = [
        _bar(1000, 560.0, 575.0, 569.55),
        _bar(2000, 565.0, 830.0, 826.55),
        _bar(3000, 570.0, 828.0, 700.0),
    ]
    points = [{"time": 1000, "price": 826.55}, {"time": 3000, "price": 569.55}]
    top, bottom = validate_proposal("zone", "balance", points, BarSeries(bars), 0.1, DEFAULTS)
    # Both are closes inside the zone's span: kept exactly, still labelled as tool prices.
    assert top == {"time": 1000, "price": 826.55, "price_source": "tool"}
    assert bottom == {"time": 3000, "price": 569.55, "price_source": "tool"}
    (line,) = validate_proposal(
        "hline", "support", [{"time": 1000, "price": 569.55}], BarSeries(bars), 0.1, DEFAULTS
    )
    assert line == {"time": 1000, "price": 569.55, "price_source": "tool"}
    # A price that is not a bar value is still snapped to the tick and marked.
    (off,) = validate_proposal(
        "hline", "support", [{"time": 1000, "price": 569.57}], BarSeries(bars), 0.1, DEFAULTS
    )
    assert off == {"time": 1000, "price": 569.6, "price_source": "snapped"}
    # An hline only borrows values of its own anchor bar, not of other bars.
    (other,) = validate_proposal(
        "hline", "support", [{"time": 3000, "price": 826.55}], BarSeries(bars), 0.1, DEFAULTS
    )
    assert other["price"] == 826.6 and other["price_source"] == "snapped"


def test_an_adjusted_close_off_the_paise_grid_is_still_snapped() -> None:
    """Only a real exchange price (whole paise) is kept; an adjusted value is not."""
    bars = [_bar(1000, 1090.0, 1100.0, 1097.6684), _bar(2000, 1090.0, 1100.0, 1095.0)]
    (point,) = validate_proposal(
        "hline", "support", [{"time": 1000, "price": 1097.6684}], BarSeries(bars), 0.05, DEFAULTS
    )
    assert point == {"time": 1000, "price": 1097.65, "price_source": "snapped"}


def test_an_image_estimate_equal_to_a_close_is_still_an_estimate() -> None:
    bars = [_bar(1000, 560.0, 575.0, 569.55), _bar(2000, 565.0, 580.0, 570.0)]
    raw = [{"time": 1000, "price": 569.55, "price_source": "estimated_image"}]
    (point,) = validate_proposal("hline", "support", raw, BarSeries(bars), 0.1, DEFAULTS)
    assert point["price_source"] == "estimated_image"


def test_an_image_estimate_stays_an_estimate_when_rounded_to_the_tick() -> None:
    """Tick rounding is not a confirmation: 'estimated from image' must survive it."""
    raw = [{"time": 2000, "price": 104.03, "price_source": "estimated_image"}]
    (point,) = validate_proposal("hline", "resistance", raw, _series(), 0.05, DEFAULTS)
    assert point == {"time": 2000, "price": 104.05, "price_source": "estimated_image"}


def test_price_outside_the_bar_range_plus_tolerance_is_rejected() -> None:
    # Bar 2000: 100..104, close 103 -> tolerance max(0.1, 0.2575).
    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "hline", "resistance", [{"time": 2000, "price": 104.5}], _series(), 0.05, DEFAULTS
        )
    assert info.value.hints["allowed"] == [pytest.approx(99.7425), pytest.approx(104.2575)]
    assert info.value.hints["bar"]["high"] == 104.0
    # Inside the tolerance passes.
    validate_proposal(
        "hline", "resistance", [{"time": 2000, "price": 104.25}], _series(), 0.05, DEFAULTS
    )


def test_tolerance_is_read_from_settings() -> None:
    loose = ChartTolerances(price_tolerance_pct=1.0)
    validate_proposal(
        "hline", "resistance", [{"time": 2000, "price": 104.5}], _series(), 0.05, loose
    )
    strict = ChartTolerances(price_tolerance_pct=0.0, price_tolerance_ticks=0)
    with pytest.raises(GeometryError):
        validate_proposal(
            "hline", "resistance", [{"time": 2000, "price": 104.05}], _series(), 0.05, strict
        )


def test_swing_high_must_sit_at_the_bar_high_and_low_at_the_low() -> None:
    validate_proposal("swing", "HH", [{"time": 3000, "price": 106.0}], _series(), 0.05, DEFAULTS)
    validate_proposal("swing", "LL", [{"time": 3000, "price": 102.0}], _series(), 0.05, DEFAULTS)
    with pytest.raises(GeometryError):
        validate_proposal(
            "swing", "HH", [{"time": 3000, "price": 102.0}], _series(), 0.05, DEFAULTS
        )
    with pytest.raises(GeometryError):
        validate_proposal(
            "swing", "HL", [{"time": 3000, "price": 106.0}], _series(), 0.05, DEFAULTS
        )


def test_zone_edges_are_checked_against_the_whole_span() -> None:
    # Span 1000..3000 covers lows down to 99 and highs up to 106.
    points = validate_proposal(
        "zone",
        "balance",
        [{"time": 1000, "price": 106.0}, {"time": 3000, "price": 99.0}],
        _series(),
        0.05,
        DEFAULTS,
    )
    assert [p["price"] for p in points] == [106.0, 99.0]
    with pytest.raises(GeometryError) as info:
        validate_proposal(
            "zone",
            "supply",
            [{"time": 1000, "price": 110.0}, {"time": 2000, "price": 103.0}],
            _series(),
            0.05,
            DEFAULTS,
        )
    assert info.value.hints["span"] == {"low": 99.0, "high": 104.0}


def test_two_point_tools_need_two_bars_and_zones_two_prices() -> None:
    with pytest.raises(GeometryError):
        validate_proposal(
            "trendline",
            "trend",
            [{"time": 2000, "price": 101.0}, {"time": 2000, "price": 102.0}],
            _series(),
            0.05,
            DEFAULTS,
        )
    with pytest.raises(GeometryError):
        validate_proposal(
            "zone",
            "balance",
            [{"time": 1000, "price": 100.0}, {"time": 3000, "price": 100.01}],
            _series(),
            0.05,
            DEFAULTS,
        )


def test_text_uses_the_looser_text_tolerance() -> None:
    # 5 percent of the close (105) is 5.25 above the high of 106.
    validate_proposal("text", "note", [{"time": 3000, "price": 111.0}], _series(), 0.05, DEFAULTS)
    with pytest.raises(GeometryError):
        validate_proposal(
            "text", "note", [{"time": 3000, "price": 112.0}], _series(), 0.05, DEFAULTS
        )


def test_vline_without_price_is_anchored_on_the_close() -> None:
    (point,) = validate_proposal(
        "vline", "event", [{"time": 2000, "price": None}], _series(), 0.05, DEFAULTS
    )
    assert point == {"time": 2000, "price": 103.0, "price_source": "snapped"}
    # Any price is fine for a vertical line; only its time matters.
    (far,) = validate_proposal(
        "vline", "event", [{"time": 2000, "price": 500.02}], _series(), 0.05, DEFAULTS
    )
    assert far["price"] == 500.0


# Human corrections.


def test_human_points_snap_to_nearest_bar_and_tick_without_range_check() -> None:
    points = snap_human_points(
        "trendline",
        [{"time": 1400, "price": 97.123}, {"time": 2700, "price": 120.0}],
        _series(),
        0.05,
    )
    assert points == [
        {"time": 1000, "price": 97.1, "price_source": "human"},
        {"time": 3000, "price": 120.0, "price_source": "human"},
    ]


def test_human_points_that_collapse_onto_one_bar_are_rejected() -> None:
    with pytest.raises(GeometryError):
        snap_human_points(
            "trendline",
            [{"time": 1900, "price": 100}, {"time": 2100, "price": 101}],
            _series(),
            0.05,
        )
    with pytest.raises(GeometryError):
        snap_human_points("hline", [{"time": 1000, "price": 1}], BarSeries([]), 0.05)


# Saved tolerances.


def test_tolerances_default_when_unset(db: Session) -> None:
    assert chart_settings.load_tolerances(db) == ChartTolerances()


def test_tolerances_round_trip_through_app_settings(db: Session) -> None:
    saved = chart_settings.save_tolerances(db, {"price_tolerance_pct": 1.5, "hint_count": 4})
    assert saved.price_tolerance_pct == 1.5
    assert settings_repo.get_value(db, chart_settings.TOLERANCES_KEY)["hint_count"] == 4
    assert chart_settings.load_tolerances(db).hint_count == 4


def test_invalid_stored_tolerances_fall_back_to_defaults(db: Session) -> None:
    settings_repo.set_value(db, chart_settings.TOLERANCES_KEY, {"price_tolerance_pct": -3})
    db.commit()
    assert chart_settings.load_tolerances(db) == ChartTolerances()


def test_invalid_tolerance_write_is_refused(db: Session) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        chart_settings.save_tolerances(db, {"default_tick_size": 0})
    assert settings_repo.get_value(db, chart_settings.TOLERANCES_KEY) is None
