"""Custom resampling on synthetic fixtures: intraday sessions and calendar rules.

Pure functions only (no database, no network).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.db.repositories.ohlcv import BarRow
from app.services.resample import (
    FRIDAY,
    SUNDAY,
    CalendarRule,
    calendar_rule,
    period_end,
    period_start,
    resample_daily,
    resample_intraday,
)
from app.services.sessions import SessionWindow
from app.services.timeframe_rules import EPOCH_MONDAY, parse_timeframe

IST = ZoneInfo("Asia/Kolkata")
MON = date(2026, 12, 14)


def at(day: date, hh: int, mm: int = 0) -> int:
    return int(datetime.combine(day, time(hh, mm), tzinfo=IST).timestamp())


def hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")


def bar(ts: int, seq: int = 0) -> BarRow:
    price = 100.0 + seq
    return BarRow(
        ts=ts, open=price, high=price + 2, low=price - 1, close=price + 1, volume=10.0, oi=seq
    )


def session_bars(
    day: date, step_min: int, start: tuple[int, int] = (9, 15), end: tuple[int, int] = (15, 30)
) -> list[BarRow]:
    out, cursor, stop, seq = [], at(day, *start), at(day, *end), 0
    while cursor < stop:
        out.append(bar(cursor, seq))
        cursor += step_min * 60
        seq += 1
    return out


def intraday(rows: list[BarRow], code: str, base_min: int, *, now: int, exchange: str = "NSE"):
    return resample_intraday(
        rows,
        seconds=parse_timeframe(code).seconds,
        base_seconds=base_min * 60,
        exchange=exchange,
        now_ts=now,
    )


LATER = at(MON + timedelta(days=30), 12)


def test_75m_from_15m_gives_five_bars_per_nse_session() -> None:
    rows = session_bars(MON, 15) + session_bars(MON + timedelta(days=1), 15)
    out = intraday(rows, "75m", 15, now=LATER)
    assert [hm(r["ts"]) for r in out] == ["09:15", "10:30", "11:45", "13:00", "14:15"] * 2
    assert not any(r["incomplete"] or r["session_truncated"] for r in out)
    # Each session restarts at its own open, not at a multiple from midnight.
    assert out[5]["ts"] == at(MON + timedelta(days=1), 9, 15)


def test_ohlcv_and_oi_aggregation() -> None:
    rows = session_bars(MON, 15)
    first = intraday(rows, "75m", 15, now=LATER)[0]
    group = rows[:5]
    assert first["open"] == group[0]["open"]
    assert first["high"] == max(r["high"] for r in group)
    assert first["low"] == min(r["low"] for r in group)
    assert first["close"] == group[-1]["close"]
    assert first["volume"] == sum(r["volume"] for r in group)
    assert first["oi"] == group[-1]["oi"]


def test_2h_on_nse_truncates_the_last_bar_of_each_session() -> None:
    out = intraday(session_bars(MON, 60), "2H", 60, now=LATER)
    assert [hm(r["ts"]) for r in out] == ["09:15", "11:15", "13:15", "15:15"]
    assert [r["session_truncated"] for r in out] == [False, False, False, True]
    assert not any(r["incomplete"] for r in out)  # truncated is not incomplete


def test_holiday_gap_has_no_bars_and_no_shift() -> None:
    rows = session_bars(MON, 15) + session_bars(MON + timedelta(days=2), 15)  # Tue holiday
    out = intraday(rows, "75m", 15, now=LATER)
    assert len(out) == 10
    assert out[5]["ts"] == at(MON + timedelta(days=2), 9, 15)


def test_half_day_muhurat_style_short_session() -> None:
    # A regular day, then a special evening session (18:00 to 19:15).
    rows = session_bars(MON, 15) + session_bars(MON + timedelta(days=1), 15, (18, 0), (19, 15))
    out = intraday(rows, "1h", 15, now=LATER)
    special = [r for r in out if r["ts"] >= at(MON + timedelta(days=1), 0)]
    assert [hm(r["ts"]) for r in special] == ["18:00", "19:00"]
    assert [r["session_truncated"] for r in special] == [False, True]
    assert special[0]["volume"] == 40 and special[1]["volume"] == 10

    # A known half-day that closes at 13:00: the last 2H bar is cut by the close.
    rows = session_bars(MON, 15, end=(13, 0))
    known = {MON: SessionWindow(at(MON, 9, 15), at(MON, 13, 0))}
    half = resample_intraday(
        rows, seconds=7200, base_seconds=900, exchange="NSE", now_ts=LATER, known=known
    )
    assert [hm(r["ts"]) for r in half] == ["09:15", "11:15"]
    assert half[-1]["session_truncated"] and not half[-1]["incomplete"]


def test_symbol_that_stops_early_is_not_truncated() -> None:
    # Review findings 5 and 19: an illiquid contract whose last 15m bar is
    # 13:30 on a full day. The 13:00 75m bar is neither truncated by the
    # session nor left incomplete after the close.
    rows = session_bars(MON, 15, end=(13, 45))
    out = intraday(rows, "75m", 15, now=LATER)
    assert hm(out[-1]["ts"]) == "13:00"
    assert not out[-1]["session_truncated"] and not out[-1]["incomplete"]
    illiquid = intraday(session_bars(MON, 15, (11, 45), (12, 30)), "75m", 15, now=LATER)
    assert [hm(r["ts"]) for r in illiquid] == ["11:45"]
    assert not illiquid[0]["session_truncated"]


def test_late_open_known_session_anchors_at_its_open() -> None:
    # Review finding 3: Muhurat 2025 ran 13:45 to 14:45. Without the window
    # the 75m lattice stamped bars at 13:00 and 14:15.
    rows = session_bars(MON, 15, (13, 45), (14, 45))
    known = {MON: SessionWindow(at(MON, 13, 45), at(MON, 14, 45))}
    out = resample_intraday(
        rows, seconds=4500, base_seconds=900, exchange="NSE", now_ts=LATER, known=known
    )
    assert [hm(r["ts"]) for r in out] == ["13:45"]
    assert out[0]["session_truncated"] and not out[0]["incomplete"]
    assert out[0]["volume"] == 40
    # Muhurat 2026 (14:20) on a 5m base, 25m custom.
    rows = session_bars(MON, 5, (14, 20), (15, 30))
    known = {MON: SessionWindow(at(MON, 14, 20), at(MON, 15, 30))}
    out = resample_intraday(
        rows, seconds=1500, base_seconds=300, exchange="NSE", now_ts=LATER, known=known
    )
    assert [hm(r["ts"]) for r in out] == ["14:20", "14:45", "15:10"]


def test_pre_open_bar_folds_into_the_first_bar() -> None:
    # Review finding 7: a 09:07 bar no longer moves the 7m grid.
    rows = [bar(at(MON, 9, 7), 99), *session_bars(MON, 1)]
    out = intraday(rows, "7m", 1, now=LATER)
    assert [hm(r["ts"]) for r in out[:3]] == ["09:15", "09:22", "09:29"]
    assert out[0]["open"] == rows[0]["open"] and out[0]["volume"] == 80


def test_mcx_evening_session() -> None:
    rows = session_bars(MON, 15, (9, 0), (23, 30))
    out = intraday(rows, "75m", 15, now=LATER, exchange="MCX")
    assert hm(out[0]["ts"]) == "09:00"
    assert hm(out[-1]["ts"]) == "22:45"
    assert out[-1]["session_truncated"] and not out[-2]["session_truncated"]
    assert all(datetime.fromtimestamp(r["ts"], IST).date() == MON for r in out)


def test_crypto_24x7_anchors_at_utc_midnight() -> None:
    # Review finding 2: UTC-aligned 1h candles (05:30 IST, 06:30 IST, ...),
    # as OpenAlgo's crypto broker returns them.
    start = int(datetime.combine(MON, time(0, 0), tzinfo=UTC).timestamp())
    rows = [bar(start + 3600 * h, h) for h in range(48)]
    out = intraday(rows, "4H", 60, now=LATER, exchange="CRYPTO")
    assert [hm(r["ts"]) for r in out[:6]] == ["05:30", "09:30", "13:30", "17:30", "21:30", "01:30"]
    assert len(out) == 12 and not any(r["session_truncated"] for r in out)
    assert all(r["volume"] == 40 for r in out)  # four whole base bars in every bar
    assert out[0]["open"] == rows[0]["open"] and out[0]["close"] == rows[3]["close"]
    # 5H does not divide a day: the last bar of each UTC day is cut at 00:00 UTC.
    five = intraday(rows, "5H", 60, now=LATER, exchange="CRYPTO")
    assert hm(five[4]["ts"]) == "01:30" and five[4]["session_truncated"]
    assert hm(five[5]["ts"]) == "05:30"


def test_session_in_progress_flags_only_the_last_bar() -> None:
    rows = session_bars(MON, 15, end=(12, 0))
    out = intraday(rows, "75m", 15, now=at(MON, 12, 0))
    assert [hm(r["ts"]) for r in out] == ["09:15", "10:30", "11:45"]
    assert [r["incomplete"] for r in out] == [False, False, True]
    # A bar exactly filled while the session runs is still incomplete: the
    # session may revise it until the base bar closes.
    exact = intraday(session_bars(MON, 15, end=(11, 45)), "75m", 15, now=at(MON, 11, 46))
    assert exact[-1]["incomplete"]


def test_tail_fetched_before_the_close_stays_incomplete() -> None:
    # Review finding 6: the 15m tail fetched at 15:28 (the 15:15 bar covers
    # 15:15 to 15:28). At 15:31 the 14:15 75m bar is still missing data.
    rows = session_bars(MON, 15)

    def build(now: int, as_of: int, *, tail: bool = True) -> list:
        return resample_intraday(
            rows,
            seconds=4500,
            base_seconds=900,
            exchange="NSE",
            now_ts=now,
            data_as_of=as_of,
            tail=tail,
        )

    assert build(at(MON, 15, 31), at(MON, 15, 28))[-1]["incomplete"]
    # Refetched after the close plus the settle grace: final.
    assert not build(at(MON, 15, 36), at(MON, 15, 33))[-1]["incomplete"]
    # A window in the past never ends in an incomplete bar.
    assert not build(at(MON, 15, 31), at(MON, 15, 28), tail=False)[-1]["incomplete"]
    # Without a fetch time the clock is the data time.
    assert intraday(rows, "75m", 15, now=at(MON, 15, 31))[-1]["incomplete"]
    assert not intraday(rows, "75m", 15, now=LATER)[-1]["incomplete"]


def test_empty_input_unsorted_and_duplicates() -> None:
    assert intraday([], "75m", 15, now=LATER) == []
    rows = session_bars(MON, 15)
    shuffled = [*reversed(rows), rows[0]]
    assert intraday(shuffled, "75m", 15, now=LATER) == intraday(rows, "75m", 15, now=LATER)
    with pytest.raises(ValueError):
        resample_intraday(rows, seconds=4500, base_seconds=600, exchange="NSE", now_ts=LATER)


# Calendar rules (D base).


def d_bar(day: date, seq: int) -> BarRow:
    return bar(at(day, 0), seq)


def weekdays(start: date, end: date, skip: frozenset[date] = frozenset()) -> list[date]:
    out, day = [], start
    while day <= end:
        if day.weekday() < 5 and day not in skip:
            out.append(day)
        day += timedelta(days=1)
    return out


def test_2d_groups_weekdays_from_the_epoch_anchor() -> None:
    rule = calendar_rule(parse_timeframe("2D"), exchange="NSE")
    days = weekdays(date(2026, 12, 7), date(2026, 12, 18))
    out = resample_daily([d_bar(d, i) for i, d in enumerate(days)], rule, today=date(2027, 1, 1))
    stamps = [datetime.fromtimestamp(r["ts"], IST).date() for r in out]
    # The epoch Monday 1970-01-05 starts a pair, so pairs follow from it.
    pair_starts = [d for d in days if rule.index(d) != rule.index(d - timedelta(days=1))]
    assert stamps == [d for d in days if d in pair_starts or d == days[0]]
    assert all(r["volume"] in (10.0, 20.0) for r in out)
    assert rule.index(EPOCH_MONDAY) == 0 and rule.index(EPOCH_MONDAY + timedelta(days=2)) == 1


def test_2d_holiday_shortens_a_group_without_shifting_later_ones() -> None:
    rule = calendar_rule(parse_timeframe("2D"), exchange="NSE")
    span = weekdays(date(2026, 12, 7), date(2026, 12, 31))
    full = resample_daily([d_bar(d, 0) for d in span], rule, today=date(2027, 1, 10))
    holiday = date(2026, 12, 25)
    gapped = resample_daily(
        [d_bar(d, 0) for d in span if d != holiday], rule, today=date(2027, 1, 10)
    )
    # Only the group holding the holiday changes (one day short, stamped at
    # its next trading day); every other group keeps its days and stamp.
    hit = rule.index(holiday)

    def untouched(rows: list) -> list[int]:
        return [
            r["ts"] for r in rows if rule.index(datetime.fromtimestamp(r["ts"], IST).date()) != hit
        ]

    assert untouched(full) == untouched(gapped)
    assert len(full) == len(gapped)


def test_3d_and_crypto_calendar_days() -> None:
    rule = calendar_rule(parse_timeframe("3D"), exchange="CRYPTO")
    assert not rule.weekdays_only
    start = rule.first_day(rule.index(date(2026, 12, 1)))
    days = [start + timedelta(days=i) for i in range(9)]  # weekends trade too
    out = resample_daily(
        [d_bar(d, i) for i, d in enumerate(days)],
        rule,
        today=days[-1],
        week_last_weekday=SUNDAY,
    )
    stamps = [datetime.fromtimestamp(r["ts"], IST).date() for r in out]
    assert stamps == [days[0], days[3], days[6]]
    assert [r["volume"] for r in out] == [30.0, 30.0, 30.0]
    assert [r["complete"] for r in out] == [True, True, False]  # the last runs until today

    nse = calendar_rule(parse_timeframe("3D"), exchange="NSE")
    assert nse.weekdays_only


def test_2w_pairs_are_fixed_from_the_epoch() -> None:
    rule = calendar_rule(parse_timeframe("2W"), exchange="NSE")
    start = period_start(date(2026, 11, 30), rule)  # data starts at a pair start
    days = weekdays(start, date(2026, 12, 25), skip=frozenset({date(2026, 12, 14)}))
    out = resample_daily([d_bar(d, i) for i, d in enumerate(days)], rule, today=date(2027, 1, 4))
    for row in out:
        day = datetime.fromtimestamp(row["ts"], IST).date()
        weeks = (day - EPOCH_MONDAY).days // 7
        first_of_pair = weeks % 2 == 0
        # A bar is stamped at its first trading day: Monday of the pair's first
        # week, or the next trading day after a holiday.
        assert first_of_pair or day.weekday() > 0
    assert period_start(date(2026, 12, 16), rule).weekday() == 0
    assert (
        period_end(date(2026, 12, 16), rule, week_last_weekday=FRIDAY)
        - period_start(date(2026, 12, 16), rule)
    ).days == 11


def test_quarter_and_year_follow_the_calendar() -> None:
    q = calendar_rule(parse_timeframe("Q"), exchange="NSE")
    assert period_start(date(2026, 5, 20), q) == date(2026, 4, 1)
    assert period_end(date(2026, 5, 20), q) == date(2026, 6, 30)
    y = calendar_rule(parse_timeframe("Y"), exchange="NSE")
    assert period_start(date(2026, 5, 20), y) == date(2026, 1, 1)
    assert period_end(date(2026, 5, 20), y) == date(2026, 12, 31)
    days = weekdays(date(2026, 1, 1), date(2026, 7, 10))
    out = resample_daily([d_bar(d, i) for i, d in enumerate(days)], q, today=date(2026, 7, 10))
    stamps = [datetime.fromtimestamp(r["ts"], IST).date() for r in out]
    assert stamps == [date(2026, 1, 1), date(2026, 4, 1), date(2026, 7, 1)]
    assert [r["complete"] for r in out] == [True, True, False]


def test_w_and_m_are_special_cases_of_calendar_rules() -> None:
    assert period_start(date(2026, 12, 16), "W") == period_start(
        date(2026, 12, 16), CalendarRule("week")
    )
    assert period_end(date(2026, 12, 16), "W", week_last_weekday=SUNDAY) == date(2026, 12, 20)
    rule = CalendarRule("day", 2)
    assert (
        period_start(date(2026, 12, 14), rule)
        <= date(2026, 12, 14)
        <= period_end(date(2026, 12, 14), rule)
    )
    with pytest.raises(ValueError):
        CalendarRule("day", 0)
    with pytest.raises(ValueError):
        calendar_rule(parse_timeframe("75m"), exchange="NSE")


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_day_rule_periods_tile_the_calendar(count: int) -> None:
    rule = CalendarRule("day", count)
    day = date(2026, 1, 1)
    while day < date(2026, 3, 1):
        index = rule.index(day)
        assert rule.first_day(index) <= day
        assert day <= rule.last_day(index) or day.weekday() >= 5
        day += timedelta(days=1)


# Stability: appending base bars never changes an earlier completed bar.


def _nse_series(draw_days: list[tuple[int, int, int]], base_min: int) -> list[BarRow]:
    """Sessions from (kind, cut, holes) triples: regular, half-day or special."""
    rows: list[BarRow] = []
    day = date(2026, 11, 2)
    seq = 0
    for kind, cut, holes in draw_days:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        if kind == 0:  # holiday
            day += timedelta(days=1)
            continue
        if kind == 1:
            bars = session_bars(day, base_min)
        elif kind == 2:  # half-day ending early
            bars = session_bars(day, base_min, end=(11 + cut % 3, 0))
        else:  # Muhurat-style evening session
            bars = session_bars(day, base_min, (18, 0), (19, 15))
        for index, row in enumerate(bars):
            if holes and index % (holes + 3) == 1:
                continue  # an illiquid minute with no trade
            rows.append(bar(row["ts"], seq))
            seq += 1
        day += timedelta(days=1)
    return rows


@settings(max_examples=60, deadline=None)
@given(
    days=st.lists(
        st.tuples(st.integers(0, 3), st.integers(0, 5), st.integers(0, 3)),
        min_size=1,
        max_size=6,
    ),
    split=st.floats(0.0, 1.0),
    code_and_base=st.sampled_from([("75m", 15), ("2H", 60), ("2H", 15), ("25m", 5), ("1h", 15)]),
)
def test_appending_bars_never_changes_completed_bars(
    days: list[tuple[int, int, int]], split: float, code_and_base: tuple[str, int]
) -> None:
    code, base_min = code_and_base
    rows = _nse_series(days, base_min)
    if not rows:
        return
    cut = max(1, int(len(rows) * split))
    prefix = rows[:cut]
    base_seconds = base_min * 60
    seconds = parse_timeframe(code).seconds

    def build(part: list[BarRow]) -> list:
        # The clock is when the last base bar of ``part`` closed: live data.
        now = int(part[-1]["ts"]) + base_seconds
        return resample_intraday(
            part, seconds=seconds, base_seconds=base_seconds, exchange="NSE", now_ts=now
        )

    early = build(prefix)
    full = {row["ts"]: row for row in build(rows)}
    assert sum(1 for row in early if row["incomplete"]) <= 1
    for row in early:
        if row["incomplete"]:
            continue
        assert full[row["ts"]] == row


@settings(max_examples=40, deadline=None)
@given(
    skip=st.sets(st.integers(0, 80), max_size=15),
    split=st.integers(1, 80),
    code=st.sampled_from(["2D", "3D", "2W", "M", "Q"]),
)
def test_daily_rules_are_stable_as_days_arrive(skip: set[int], split: int, code: str) -> None:
    rule = calendar_rule(parse_timeframe(code), exchange="NSE")
    days = [
        d for i, d in enumerate(weekdays(date(2026, 6, 1), date(2026, 10, 30))) if i not in skip
    ]
    rows = [d_bar(d, i) for i, d in enumerate(days)]
    prefix = rows[:split]
    if not prefix:
        return
    today = datetime.fromtimestamp(prefix[-1]["ts"], IST).date() + timedelta(days=1)
    early = resample_daily(prefix, rule, today=today)
    full = {row["ts"]: row for row in resample_daily(rows, rule, today=date(2030, 1, 1))}
    for row in early:
        if row["complete"]:
            assert full[row["ts"]] == {**row, "complete": True}


def test_weekend_special_session_keeps_its_week_open() -> None:
    # Review finding 4: a Sunday Muhurat (2026-11-08) is mapped into the
    # Monday to Friday week before it; while it trades, that week (and its
    # 2W period) is not complete.
    days = weekdays(date(2026, 11, 2), date(2026, 11, 6)) + [date(2026, 11, 8)]
    rows = [d_bar(day, seq) for seq, day in enumerate(days)]
    sunday = date(2026, 11, 8)
    assert resample_daily(rows, "W", today=sunday)[-1]["complete"] is False
    two_weeks = calendar_rule(parse_timeframe("2W"), exchange="NSE")
    assert resample_daily(rows, two_weeks, today=sunday)[-1]["complete"] is False
    assert resample_daily(rows, "W", today=sunday + timedelta(days=1))[-1]["complete"] is True
    # A Saturday Budget session (2025-02-01) behaves the same way.
    budget = [d_bar(day, 0) for day in weekdays(date(2025, 1, 27), date(2025, 1, 31))]
    budget.append(d_bar(date(2025, 2, 1), 1))
    assert resample_daily(budget, "W", today=date(2025, 2, 1))[-1]["complete"] is False
