"""Sessions derived from base bars: anchors, closes, half-days, special sessions."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.sessions import SESSION_HINTS, SessionHint, hint_for, split_sessions

IST = ZoneInfo("Asia/Kolkata")
MON = date(2026, 12, 14)


def at(day: date, hh: int, mm: int = 0) -> int:
    return int(datetime.combine(day, time(hh, mm), tzinfo=IST).timestamp())


def grid(day: date, start: tuple[int, int], end: tuple[int, int], step_min: int) -> list[int]:
    out, cursor, stop = [], at(day, *start), at(day, *end)
    while cursor < stop:
        out.append(cursor)
        cursor += step_min * 60
    return out


def test_hints_cover_every_exchange() -> None:
    assert hint_for("NSE").open == time(9, 15) and hint_for("NSE").close == time(15, 30)
    assert hint_for("NFO").close == time(15, 30)
    assert hint_for("CDS").open == time(9, 0) and hint_for("CDS").close == time(17, 0)
    assert hint_for("MCX").close == time(23, 30) and hint_for("MCX").latest_close == time(23, 55)
    assert hint_for("CRYPTO").always_open
    assert hint_for("UNKNOWN") == hint_for("NSE")
    assert {"NSE", "BSE", "NFO", "BFO", "CDS", "BCD", "MCX", "CRYPTO"} <= set(SESSION_HINTS)


def test_one_session_per_ist_date_and_holiday_gap() -> None:
    stamps = grid(MON, (9, 15), (15, 30), 15) + grid(MON + timedelta(days=2), (9, 15), (15, 30), 15)
    sessions = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 0) + 10**7)
    assert [s.day for s in sessions] == [MON, MON + timedelta(days=2)]  # Tuesday was a holiday
    first = sessions[0]
    assert (first.start, first.stop) == (0, 25)
    assert first.anchor_ts == at(MON, 9, 15) and first.close_ts == at(MON, 15, 30)
    assert not first.special and not first.in_progress


def test_missing_first_bars_still_anchor_at_regular_open() -> None:
    stamps = grid(MON, (9, 45), (15, 30), 15)  # no trade before 09:45
    (session,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 15)


def test_off_grid_or_early_first_bar_anchors_at_the_data() -> None:
    early = grid(MON, (9, 0), (15, 30), 15)
    (session,) = split_sessions(early, base_seconds=900, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 0)
    off_grid = grid(MON, (9, 20), (15, 30), 15)
    (session,) = split_sessions(off_grid, base_seconds=900, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 20)


def test_half_day_closes_at_its_last_bar() -> None:
    stamps = grid(MON, (9, 15), (13, 0), 15)
    (done,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 18))
    assert done.close_ts == at(MON, 13, 0) and not done.in_progress
    # The same bars at 13:05 the same day: the session may still be running.
    (running,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 13, 5))
    assert running.in_progress and running.close_ts == at(MON, 15, 30)


def test_illiquid_tail_keeps_the_regular_close() -> None:
    stamps = grid(MON, (9, 15), (15, 0), 15)  # last bar 14:45, within the shortfall
    (session,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 18))
    assert session.close_ts == at(MON, 15, 30)


def test_muhurat_special_session() -> None:
    stamps = grid(MON, (18, 0), (19, 0), 15)
    (session,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 18, 40))
    assert session.special and session.anchor_ts == at(MON, 18, 0)
    assert session.close_ts == at(MON, 19, 0)
    assert session.in_progress  # still inside the grace after the last bar
    (done,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 21))
    assert not done.in_progress


def test_mcx_evening_session_runs_past_the_regular_close() -> None:
    stamps = grid(MON, (9, 0), (23, 55), 5)
    (session,) = split_sessions(stamps, base_seconds=300, exchange="MCX", now_ts=at(MON, 23, 40))
    assert session.in_progress  # latest close hint 23:55
    assert session.anchor_ts == at(MON, 9, 0)
    (done,) = split_sessions(
        stamps, base_seconds=300, exchange="MCX", now_ts=at(MON + timedelta(days=1), 1)
    )
    assert done.close_ts == at(MON, 23, 55) and not done.in_progress


def test_crypto_days_anchor_at_ist_midnight() -> None:
    stamps = grid(MON, (0, 0), (23, 59), 60) + grid(MON + timedelta(days=1), (0, 0), (5, 0), 60)
    sessions = split_sessions(stamps, base_seconds=3600, exchange="CRYPTO", now_ts=at(MON, 0) + 1)
    assert [s.anchor_ts for s in sessions] == [at(MON, 0), at(MON + timedelta(days=1), 0)]
    assert sessions[0].close_ts == at(MON + timedelta(days=1), 0)
    now = at(MON + timedelta(days=1), 5, 30)
    assert split_sessions(stamps, base_seconds=3600, exchange="CRYPTO", now_ts=now)[1].in_progress


def test_custom_hint_and_bad_input() -> None:
    hint = SessionHint(time(10, 0), time(14, 0), time(14, 0))
    stamps = grid(MON, (10, 0), (14, 0), 30)
    (session,) = split_sessions(
        stamps, base_seconds=1800, exchange="NSE", now_ts=at(MON, 20), hint=hint
    )
    assert session.anchor_ts == at(MON, 10, 0) and session.close_ts == at(MON, 14, 0)
    assert split_sessions([], base_seconds=60, exchange="NSE", now_ts=0) == []
    with pytest.raises(ValueError):
        split_sessions(stamps, base_seconds=0, exchange="NSE", now_ts=0)
