"""Sessions derived from base bars: anchors, closes, half-days, special sessions."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.sessions import (
    SESSION_HINTS,
    SessionHint,
    SessionWindow,
    hint_for,
    session_day,
    session_day_bounds,
    split_sessions,
)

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


def test_off_grid_session_anchors_at_the_data() -> None:
    off_grid = grid(MON, (9, 20), (15, 30), 15)
    (session,) = split_sessions(off_grid, base_seconds=900, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 20)
    # A broker that stamps hour bars on the clock (09:00, 10:00, ...).
    clock = grid(MON, (9, 0), (15, 30), 60)
    (session,) = split_sessions(clock, base_seconds=3600, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 0)


def test_pre_open_bars_do_not_move_the_grid() -> None:
    # Review finding 7: a 09:07 pre-open bar, or a 09:14 placeholder, used to
    # become the anchor and shift every bar of the day off 09:15.
    for pre in ((9, 7), (9, 14), (9, 0)):
        stamps = [at(MON, *pre), *grid(MON, (9, 15), (15, 30), 1)]
        (session,) = split_sessions(stamps, base_seconds=60, exchange="NSE", now_ts=at(MON, 20))
        assert session.anchor_ts == at(MON, 9, 15), pre
        assert session.first_ts == at(MON, *pre)
    early = grid(MON, (9, 0), (15, 30), 15)
    (session,) = split_sessions(early, base_seconds=900, exchange="NSE", now_ts=at(MON, 20))
    assert session.anchor_ts == at(MON, 9, 15)


def test_a_symbol_that_stops_early_keeps_the_regular_close() -> None:
    # Review findings 5 and 19: one symbol's bars never make a half-day.
    stamps = grid(MON, (9, 15), (13, 0), 15)
    (done,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 18))
    assert done.close_ts == at(MON, 15, 30) and not done.in_progress
    (running,) = split_sessions(stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 13, 5))
    assert running.in_progress and running.close_ts == at(MON, 15, 30)


def test_known_half_day_closes_at_its_window() -> None:
    stamps = grid(MON, (9, 15), (13, 0), 15)
    known = {MON: SessionWindow(at(MON, 9, 15), at(MON, 13, 0))}
    (done,) = split_sessions(
        stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 18), known=known
    )
    assert done.close_ts == at(MON, 13, 0) and done.special and not done.in_progress
    (running,) = split_sessions(
        stamps, base_seconds=900, exchange="NSE", now_ts=at(MON, 12, 55), known=known
    )
    assert running.in_progress


def test_late_open_session_anchors_at_its_own_open() -> None:
    # Review finding 3: Muhurat 2026 opened at 14:20; on a 5m base the 14:20
    # bar is on the 09:15 grid, so the regular rule anchored it at 09:15.
    stamps = grid(MON, (14, 20), (15, 30), 5)
    known = {MON: SessionWindow(at(MON, 14, 20), at(MON, 15, 30))}
    (session,) = split_sessions(
        stamps, base_seconds=300, exchange="NSE", now_ts=at(MON, 20), known=known
    )
    assert session.anchor_ts == at(MON, 14, 20) and session.close_ts == at(MON, 15, 30)
    # MCX evening-only session on an exchange holiday (17:00 to 23:30).
    evening = grid(MON, (17, 0), (23, 30), 15)
    known = {MON: SessionWindow(at(MON, 17, 0), at(MON, 23, 30))}
    (session,) = split_sessions(
        evening, base_seconds=900, exchange="MCX", now_ts=at(MON, 23, 59), known=known
    )
    assert session.anchor_ts == at(MON, 17, 0) and session.special
    # Without a known window the regular lattice stays (an illiquid symbol).
    (plain,) = split_sessions(evening, base_seconds=900, exchange="MCX", now_ts=at(MON, 23, 59))
    assert plain.anchor_ts == at(MON, 9, 0)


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


def utc(day: date, hh: int, mm: int = 0) -> int:
    return int(datetime.combine(day, time(hh, mm), tzinfo=UTC).timestamp())


def test_crypto_days_follow_utc_dates() -> None:
    # Review finding 2: OpenAlgo's crypto candles are UTC-aligned (1h bars at
    # xx:30 IST), so a crypto session is the UTC day starting 05:30 IST.
    stamps = [utc(MON, 0) + 3600 * h for h in range(30)]
    sessions = split_sessions(stamps, base_seconds=3600, exchange="CRYPTO", now_ts=utc(MON, 1))
    assert [s.anchor_ts for s in sessions] == [utc(MON, 0), utc(MON + timedelta(days=1), 0)]
    assert [s.day for s in sessions] == [MON, MON + timedelta(days=1)]
    assert sessions[0].close_ts == utc(MON + timedelta(days=1), 0)
    assert (sessions[0].start, sessions[0].stop) == (0, 24)
    assert sessions[0].in_progress
    now = utc(MON + timedelta(days=1), 3)
    assert split_sessions(stamps, base_seconds=3600, exchange="CRYPTO", now_ts=now)[1].in_progress
    assert session_day("CRYPTO", at(MON, 3)) == MON - timedelta(days=1)
    assert session_day("NSE", at(MON, 3)) == MON
    assert session_day_bounds("CRYPTO", MON) == (utc(MON, 0), utc(MON, 0) + 86_399)
    assert session_day_bounds("NSE", MON) == (at(MON, 0), at(MON, 0) + 86_399)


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
