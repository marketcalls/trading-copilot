"""Custom timeframe codes: parsing, canonical form, base choice and stored rules."""

from __future__ import annotations

import pytest

from app.services.timeframe_rules import (
    CALENDAR_ANCHOR,
    EPOCH_ANCHOR,
    SESSION_OPEN_ANCHOR,
    TimeframeRuleError,
    build_plan,
    choose_base,
    parse_timeframe,
    plan_from_row,
)

# What the live broker offers (no seconds, no W or M).
LIVE_BASES = ["1m", "3m", "5m", "10m", "15m", "30m", "1h", "D"]


@pytest.mark.parametrize(
    ("text", "code", "display", "unit", "multiplier", "family"),
    [
        ("75m", "75m", "75m", "minute", 75, "intraday"),
        ("125m", "125m", "125m", "minute", 125, "intraday"),
        ("2h", "2h", "2H", "hour", 2, "intraday"),
        ("2H", "2h", "2H", "hour", 2, "intraday"),
        ("4H", "4h", "4H", "hour", 4, "intraday"),
        ("120m", "2h", "2H", "hour", 2, "intraday"),
        ("90 min", "90m", "90m", "minute", 90, "intraday"),
        ("H", "1h", "1H", "hour", 1, "intraday"),
        ("2D", "2D", "2D", "day", 2, "days"),
        ("3d", "3D", "3D", "day", 3, "days"),
        ("1D", "D", "D", "day", 1, "days"),
        ("2W", "2W", "2W", "week", 2, "weeks"),
        ("2 weeks", "2W", "2W", "week", 2, "weeks"),
        ("M", "M", "M", "month", 1, "months"),
        ("3M", "Q", "Q", "quarter", 1, "months"),
        ("Q", "Q", "Q", "quarter", 1, "months"),
        ("Quarterly", "Q", "Q", "quarter", 1, "months"),
        ("2Q", "6M", "6M", "month", 6, "months"),
        ("12M", "Y", "Y", "year", 1, "months"),
        ("Y", "Y", "Y", "year", 1, "months"),
        ("yearly", "Y", "Y", "year", 1, "months"),
        ("2Y", "2Y", "2Y", "year", 2, "months"),
        (" 45s ", "45s", "45s", "second", 45, "intraday"),
    ],
)
def test_parse_canonical(
    text: str, code: str, display: str, unit: str, multiplier: int, family: str
) -> None:
    spec = parse_timeframe(text)
    assert (spec.code, spec.display, spec.unit, spec.multiplier, spec.family) == (
        code,
        display,
        unit,
        multiplier,
        family,
    )


def test_lower_m_is_minutes_upper_m_is_months() -> None:
    assert parse_timeframe("3m").family == "intraday"
    assert parse_timeframe("3M").family == "months"


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("", "enter"),
        ("abc1", "not a timeframe"),
        ("5x", "unknown unit"),
        ("m", "needs a number"),
        ("0m", "at least 1"),
        ("1440m", "shorter than a day"),
        ("24h", "shorter than a day"),
        ("61D", "up to"),
        ("53W", "up to"),
        ("61M", "up to"),
        ("6Y", "up to"),
        ("1.5h", "not a timeframe"),
    ],
)
def test_parse_rejects(text: str, fragment: str) -> None:
    with pytest.raises(TimeframeRuleError, match=fragment):
        parse_timeframe(text)


@pytest.mark.parametrize(
    ("text", "base"),
    [
        ("75m", "15m"),
        ("25m", "5m"),
        ("125m", "5m"),
        ("2H", "1h"),
        ("4H", "1h"),
        ("90m", "30m"),
        ("45m", "15m"),
        ("20m", "10m"),
        ("7m", "1m"),
        ("2D", "D"),
        ("3D", "D"),
        ("2W", "D"),
        ("Q", "D"),
        ("Y", "D"),
    ],
)
def test_base_is_largest_dividing_interval(text: str, base: str) -> None:
    assert build_plan(text, LIVE_BASES).base_code == base


def test_intraday_target_no_base_divides_is_rejected() -> None:
    with pytest.raises(TimeframeRuleError, match=r"no broker interval divides 7m evenly.*5m 15m"):
        build_plan("7m", ["5m", "15m", "1h", "D"])
    with pytest.raises(TimeframeRuleError, match="90s"):
        build_plan("90s", LIVE_BASES)


def test_missing_bases_are_rejected() -> None:
    with pytest.raises(TimeframeRuleError, match="does not offer D"):
        choose_base(parse_timeframe("2D"), ["5m", "15m"])
    with pytest.raises(TimeframeRuleError, match="no intraday"):
        choose_base(parse_timeframe("75m"), ["D"])


def test_rules_and_anchors() -> None:
    intraday = build_plan("75m", LIVE_BASES)
    assert intraday.rule == {
        "version": 1,
        "family": "intraday",
        "base": "15m",
        "seconds": 4500,
        "base_seconds": 900,
        "anchor": SESSION_OPEN_ANCHOR,
    }
    assert intraday.session_anchor == SESSION_OPEN_ANCHOR
    assert intraday.base_bars_per_bar == 5
    assert "15m" in intraday.description and "session" in intraday.description

    days = build_plan("2D", LIVE_BASES)
    assert days.rule["count"] == 2 and days.session_anchor == EPOCH_ANCHOR
    assert "1970-01-05" in days.description
    assert days.base_bars_per_bar is None

    quarter = build_plan("Q", LIVE_BASES)
    assert quarter.rule["count"] == 3 and quarter.session_anchor == CALENDAR_ANCHOR
    assert len(quarter.session_anchor) <= 32 and len(EPOCH_ANCHOR) <= 32


def test_plan_from_row_round_trip_and_rejects_inconsistent_rows() -> None:
    plan = build_plan("75m", LIVE_BASES)
    again = plan_from_row("75m", "15m", plan.rule)
    assert again == plan
    with pytest.raises(TimeframeRuleError, match="canonical"):
        plan_from_row("120m", "1h", plan.rule)
    with pytest.raises(TimeframeRuleError, match="unsupported rule"):
        plan_from_row("75m", "15m", {"combine": 5})
    with pytest.raises(TimeframeRuleError, match="inconsistent"):
        plan_from_row("75m", "5m", plan.rule)
    with pytest.raises(TimeframeRuleError, match="evenly"):
        plan_from_row("75m", "1h", {**plan.rule, "base": "1h"})


def test_approx_seconds_orders_families() -> None:
    order = ["1m", "75m", "2H", "D", "2D", "W", "2W", "M", "Q", "Y"]
    lengths = [parse_timeframe(code).approx_seconds for code in order]
    assert lengths == sorted(lengths)
