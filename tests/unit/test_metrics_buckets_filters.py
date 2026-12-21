"""IST bucketing and dashboard filter validation."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.services.metrics.buckets import (
    bucket_key,
    bucket_keys,
    bucket_start,
    ist_date,
    utc_bounds,
)
from app.services.metrics.filters import (
    FilterError,
    ModelRef,
    default_filters,
    parse_filters,
    parse_model,
)

TODAY = date(2026, 12, 21)


def test_ist_day_turns_at_1830_utc() -> None:
    assert ist_date(datetime(2026, 12, 1, 18, 29, tzinfo=UTC)) == date(2026, 12, 1)
    assert ist_date(datetime(2026, 12, 1, 18, 30, tzinfo=UTC)) == date(2026, 12, 2)
    # A naive value is read as UTC, never as local time.
    assert ist_date(datetime(2026, 12, 1, 18, 30)) == date(2026, 12, 2)  # noqa: DTZ001


def test_week_buckets_start_on_monday_in_ist() -> None:
    # 2026-12-07 is a Monday. Sunday 23:00 UTC is already Monday 04:30 IST.
    assert bucket_key(datetime(2026, 12, 6, 23, 0, tzinfo=UTC), "week") == "2026-12-07"
    assert bucket_key(datetime(2026, 12, 6, 18, 0, tzinfo=UTC), "week") == "2026-11-30"
    assert bucket_start(date(2026, 12, 13), "week") == date(2026, 12, 7)
    assert bucket_start(date(2026, 12, 13), "day") == date(2026, 12, 13)


def test_bucket_keys_list_empty_buckets_too() -> None:
    assert bucket_keys(date(2026, 12, 1), date(2026, 12, 3), "day") == [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    assert bucket_keys(date(2026, 12, 2), date(2026, 12, 15), "week") == [
        "2026-11-30",
        "2026-12-07",
        "2026-12-14",
    ]
    assert bucket_keys(date(2026, 12, 3), date(2026, 12, 1), "day") == []


def test_utc_bounds_cover_whole_ist_days() -> None:
    start, end = utc_bounds(date(2026, 12, 2), date(2026, 12, 2))
    assert start == datetime(2026, 12, 1, 18, 30, tzinfo=UTC)
    assert end == datetime(2026, 12, 2, 18, 30, tzinfo=UTC)


def test_defaults_are_the_last_30_days_or_26_weeks() -> None:
    f = default_filters(today=TODAY)
    assert (f.first, f.last, f.bucket) == (date(2026, 11, 22), TODAY, "day")
    week = parse_filters({"bucket": "week"}, today=TODAY)
    # 182 days back is Tuesday 2026-06-23; the start snaps to that week's Monday.
    assert week.first == date(2026, 6, 22) and week.first.weekday() == 0


def test_a_week_range_starts_on_a_monday_so_the_first_week_is_whole() -> None:
    """Review fix: a mid-week start no longer gives a falsely low first point."""
    week = {"bucket": "week", "to": "2026-12-20"}
    sunday = parse_filters({**week, "from": "2026-12-06"}, today=TODAY)
    assert sunday.first == date(2026, 11, 30)
    monday = parse_filters({**week, "from": "2026-12-07"}, today=TODAY)
    assert monday.first == date(2026, 12, 7)
    # Day buckets keep the exact start.
    day = parse_filters({"from": "2026-12-06", "to": "2026-12-20"}, today=TODAY)
    assert day.first == date(2026, 12, 6)


def test_filters_are_normalised() -> None:
    f = parse_filters(
        {
            "symbol": " reliance ",
            "timeframe": "15m",
            "persona": "3",
            "model": "chatgpt_plan:gpt-5.1",
            "from": "2026-12-01",
            "to": "2026-12-10",
            "bucket": "",
        },
        today=TODAY,
    )
    assert f.symbol == "RELIANCE"
    assert f.model == ModelRef(slug="gpt-5.1", provider="chatgpt_plan")
    assert f.bucket == "day"
    assert f.query() == {
        "from": "2026-12-01",
        "to": "2026-12-10",
        "bucket": "day",
        "symbol": "RELIANCE",
        "timeframe": "15m",
        "persona": "3",
        "model": "chatgpt_plan:gpt-5.1",
    }


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"bucket": "month"}, "day or week"),
        ({"from": "01/12/2026"}, "look like"),
        ({"from": "2026-12-10", "to": "2026-12-01"}, "after the end"),
        ({"from": "2024-01-01", "to": "2026-12-01"}, "at most 366"),
        ({"symbol": "<script>"}, "symbol"),
        ({"timeframe": "1 h"}, "timeframe"),
        ({"persona": "a b"}, "persona"),
        ({"model": "Bad Provider:x"}, "provider"),
        ({"model": "gpt 5"}, "model id"),
    ],
)
def test_bad_filters_are_refused(raw: dict[str, str], message: str) -> None:
    with pytest.raises(FilterError, match=message):
        parse_filters(raw, today=TODAY)


def test_model_ref_matching() -> None:
    bare = parse_model("gpt-a")
    assert bare is not None and bare.provider is None
    assert bare.matches("openai_key", "gpt-a") and bare.matches("chatgpt_plan", "gpt-a")
    full = parse_model("openai_key:gpt-a")
    assert full is not None
    assert full.matches("openai_key", "gpt-a") and not full.matches("chatgpt_plan", "gpt-a")
    assert parse_model(None) is None


def test_hour_bucket_keys_and_filter_limits() -> None:
    from datetime import UTC, date, datetime

    import pytest

    from app.services.metrics.buckets import bucket_key, bucket_keys
    from app.services.metrics.filters import FilterError, parse_filters

    # 22:20 UTC is 03:50 IST the next day.
    assert bucket_key(datetime(2026, 12, 20, 22, 20, tzinfo=UTC), "hour") == "2026-12-21T03:00"
    keys = bucket_keys(date(2026, 12, 20), date(2026, 12, 21), "hour")
    assert len(keys) == 48 and keys[0] == "2026-12-20T00:00" and keys[-1] == "2026-12-21T23:00"
    today = date(2026, 12, 21)
    f = parse_filters({"bucket": "hour"}, today=today)
    assert (f.first, f.last) == (date(2026, 12, 20), today)
    with pytest.raises(FilterError, match="at most 7 days"):
        parse_filters({"bucket": "hour", "from": "2026-12-01"}, today=today)
    with pytest.raises(FilterError, match="knowledge"):
        parse_filters({"knowledge": "skill:x"}, today=today)
    with pytest.raises(FilterError, match="with or without"):
        parse_filters({"knowledge": "memory:m-1", "applied": "maybe"}, today=today)
    m = parse_filters({"knowledge": "memory:m-1", "applied": "without"}, today=today)
    assert m.to_dict()["knowledge"] == "memory:m-1" and m.to_dict()["applied"] == "without"
    assert m.knowledge_ok({"memories": []}) is True
    assert m.knowledge_ok({"memories": [{"id": "m-1", "version": 5}]}) is False
