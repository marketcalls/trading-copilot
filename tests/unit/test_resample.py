"""D to W and M resampling."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.db.repositories.ohlcv import BarRow
from app.services.resample import FRIDAY, SUNDAY, period_end, period_start, resample_daily

IST = ZoneInfo("Asia/Kolkata")


def _ts(day: date) -> int:
    return int(datetime.combine(day, time(0, 0), tzinfo=IST).timestamp())


def _bar(
    day: date, o: float, h: float, low: float, c: float, v: float = 10, oi: float = 0
) -> BarRow:
    return BarRow(ts=_ts(day), open=o, high=h, low=low, close=c, volume=v, oi=oi)


def _week(start: date, skip: set[date] | None = None) -> list[BarRow]:
    rows = []
    for i in range(5):
        day = start + timedelta(days=i)
        if skip and day in skip:
            continue
        rows.append(_bar(day, 100 + i, 110 + i, 90 - i, 105 + i, v=10 * (i + 1), oi=i))
    return rows


def test_weekly_aggregation_and_first_trading_day_stamp() -> None:
    monday = date(2026, 11, 30)
    rows = _week(monday) + _week(monday + timedelta(days=7))
    weeks = resample_daily(rows, "W", today=date(2026, 12, 20))
    assert len(weeks) == 2
    first = weeks[0]
    assert first["ts"] == _ts(monday)
    assert first["open"] == 100
    assert first["high"] == 114
    assert first["low"] == 86
    assert first["close"] == 109
    assert first["volume"] == 150
    assert first["oi"] == 4
    assert all(w["complete"] for w in weeks)


def test_holiday_monday_stamps_week_at_tuesday() -> None:
    monday = date(2026, 12, 7)
    weeks = resample_daily(_week(monday, skip={monday}), "W", today=date(2027, 1, 1))
    assert weeks[0]["ts"] == _ts(monday + timedelta(days=1))
    assert weeks[0]["open"] == 101


def test_partial_current_week_is_incomplete() -> None:
    monday = date(2026, 12, 14)
    rows = _week(monday)[:3]  # Mon to Wed
    wednesday = monday + timedelta(days=2)
    weeks = resample_daily(rows, "W", today=wednesday)
    assert weeks[-1]["complete"] is False
    # On Saturday the Monday to Friday week is over.
    assert resample_daily(rows, "W", today=monday + timedelta(days=5))[-1]["complete"] is True
    # A crypto week runs to Sunday.
    crypto = resample_daily(rows, "W", today=monday + timedelta(days=5), week_last_weekday=SUNDAY)
    assert crypto[-1]["complete"] is False


def test_monthly_aggregation_and_partial_month() -> None:
    rows = [
        _bar(date(2026, 11, 2), 10, 12, 9, 11, v=1),
        _bar(date(2026, 11, 30), 11, 15, 10, 14, v=2),
        _bar(date(2026, 12, 1), 14, 16, 13, 15, v=3),
        _bar(date(2026, 12, 15), 15, 20, 8, 19, v=4),
    ]
    months = resample_daily(rows, "M", today=date(2026, 12, 16))
    assert [m["ts"] for m in months] == [_ts(date(2026, 11, 2)), _ts(date(2026, 12, 1))]
    assert months[0] | {} == {
        "ts": _ts(date(2026, 11, 2)),
        "open": 10.0,
        "high": 15.0,
        "low": 9.0,
        "close": 14.0,
        "volume": 3.0,
        "oi": 0.0,
        "complete": True,
    }
    assert months[1]["low"] == 8 and months[1]["complete"] is False


def test_unsorted_input_and_empty() -> None:
    monday = date(2026, 11, 30)
    rows = list(reversed(_week(monday)))
    assert resample_daily(rows, "W", today=date(2027, 1, 1))[0]["open"] == 100
    assert resample_daily([], "M", today=date(2027, 1, 1)) == []
    with pytest.raises(ValueError):
        resample_daily(rows, "Q", today=date(2027, 1, 1))  # type: ignore[arg-type]


def test_period_bounds() -> None:
    wed = date(2026, 12, 16)
    assert period_start(wed, "W") == date(2026, 12, 14)
    assert period_end(wed, "W") == date(2026, 12, 20)
    assert period_end(wed, "W", week_last_weekday=FRIDAY) == date(2026, 12, 18)
    assert period_start(wed, "M") == date(2026, 12, 1)
    assert period_end(wed, "M") == date(2026, 12, 31)
    assert period_end(date(2028, 2, 10), "M") == date(2028, 2, 29)
