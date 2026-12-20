"""History DataFrame normalisation: D (naive UTC) and intraday (IST-aware)."""

from __future__ import annotations

import pandas as pd
import pytest

from app.adapters.openalgo.normalise import (
    OUTPUT_COLUMNS,
    NormaliseError,
    frame_to_rows,
    rows_in_range,
)
from tests.fixtures.fake_openalgo import load_fixture, sdk_frame


def test_daily_fixture_round_trips_to_raw_epoch_seconds() -> None:
    raw = load_fixture("history_D.json")["data"]
    frame = sdk_frame(raw, "D")
    assert frame.index.tz is None  # the SDK leaves D naive
    rows = frame_to_rows(frame)
    assert [r["ts"] for r in rows] == [r["timestamp"] for r in raw]
    assert tuple(rows[0]) == OUTPUT_COLUMNS
    assert rows[0]["open"] == raw[0]["open"]
    assert rows[0]["volume"] == float(raw[0]["volume"])


def test_intraday_fixture_round_trips_to_raw_epoch_seconds() -> None:
    raw = load_fixture("history_5m.json")["data"]
    frame = sdk_frame(raw, "5m")
    assert str(frame.index.tz) == "Asia/Kolkata"
    rows = frame_to_rows(frame)
    assert [r["ts"] for r in rows] == [r["timestamp"] for r in raw]
    assert len(rows) == 75


def test_naive_daily_and_aware_intraday_mean_the_same_instant() -> None:
    instant = 1_765_823_400  # 2025-12-15 18:30 UTC == 2025-12-16 00:00 IST
    bar = {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10, "oi": 0}
    daily = sdk_frame([{"timestamp": instant, **bar}], "D")
    intraday = sdk_frame([{"timestamp": instant, **bar}], "1h")
    assert daily.index[0] != intraday.index[0].tz_localize(None)  # different wall clocks
    assert frame_to_rows(daily)[0]["ts"] == frame_to_rows(intraday)[0]["ts"] == instant


def test_sorted_deduplicated_and_column_order() -> None:
    idx = pd.DatetimeIndex(
        ["2026-01-02 09:20", "2026-01-02 09:15", "2026-01-02 09:20"], tz="Asia/Kolkata"
    )
    frame = pd.DataFrame(
        {
            "close": [3.0, 1.0, 9.0],
            "high": [4.0, 2.0, 9.0],
            "low": [2.0, 0.5, 9.0],
            "oi": [5, 0, 9],
            "open": [2.5, 0.8, 9.0],
            "volume": [100, 50, 9],
        },
        index=idx,
    )
    rows = frame_to_rows(frame)
    assert [r["ts"] for r in rows] == sorted({r["ts"] for r in rows})
    assert len(rows) == 2
    assert rows[1]["close"] == 3.0  # first duplicate wins, as in the SDK
    assert list(rows[0]) == list(OUTPUT_COLUMNS)
    assert all(isinstance(r["ts"], int) for r in rows)


def test_missing_optional_columns_default_to_zero() -> None:
    frame = pd.DataFrame(
        {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]},
        index=pd.DatetimeIndex(["2026-01-02"]),
    )
    row = frame_to_rows(frame)[0]
    assert row["volume"] == 0.0 and row["oi"] == 0.0


def test_rows_with_missing_prices_are_dropped() -> None:
    frame = pd.DataFrame(
        {"open": [1.0, None], "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0]},
        index=pd.DatetimeIndex(["2026-01-02", "2026-01-05"]),
    )
    assert len(frame_to_rows(frame)) == 1


def test_timestamp_column_and_numeric_index_are_accepted() -> None:
    frame = pd.DataFrame(
        {"timestamp": [100, 50], "open": [1, 2], "high": [1, 2], "low": [1, 2], "close": [1, 2]}
    )
    assert [r["ts"] for r in frame_to_rows(frame)] == [50, 100]


def test_bad_shapes_raise() -> None:
    with pytest.raises(NormaliseError):
        frame_to_rows(pd.DataFrame({"open": [1.0]}, index=pd.DatetimeIndex(["2026-01-02"])))
    with pytest.raises(NormaliseError):
        frame_to_rows({"status": "error"})  # type: ignore[arg-type]
    assert frame_to_rows(pd.DataFrame()) == []


def test_rows_in_range_is_inclusive() -> None:
    rows = frame_to_rows(sdk_frame(load_fixture("history_D.json")["data"], "D"))
    first, last = rows[0]["ts"], rows[-1]["ts"]
    assert len(rows_in_range(rows, first, last)) == len(rows)
    assert len(rows_in_range(rows, first + 1, last - 1)) == len(rows) - 2
