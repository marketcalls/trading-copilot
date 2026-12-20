"""Exchange-level session windows: published sessions and the cache reference."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories.ohlcv import BarRow, SeriesKey
from app.services.session_calendar import (
    family,
    published_windows,
    reference_windows,
    session_windows,
)
from app.services.sessions import SessionWindow

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 20, 6, 30, tzinfo=UTC)


def at(day: date, hh: int, mm: int = 0) -> int:
    return int(datetime.combine(day, time(hh, mm), tzinfo=IST).timestamp())


def store(
    db: Session,
    symbol: str,
    exchange: str,
    interval: str,
    day: date,
    start: tuple[int, int],
    end: tuple[int, int],
    step_min: int,
) -> None:
    key = SeriesKey(symbol, exchange, interval)
    rows, cursor = [], at(day, *start)
    while cursor < at(day, *end):
        rows.append(BarRow(ts=cursor, open=1.0, high=2.0, low=0.5, close=1.5, volume=1.0, oi=0.0))
        cursor += step_min * 60
    ohlcv_repo.upsert_bars(db, key, rows)
    day_start = at(day, 0)
    ohlcv_repo.replace_coverage(db, key, [(day_start, day_start + 86_399, True)])
    db.commit()


def test_families_share_regular_hours() -> None:
    assert set(family("NSE")) == {"NSE", "BSE", "NSE_INDEX", "BSE_INDEX", "NFO", "BFO"}
    assert set(family("MCX")) == {"MCX", "MCX_INDEX"}
    assert "CRYPTO" not in family("CRYPTO")


def test_published_muhurat_sessions() -> None:
    windows = published_windows("NSE", date(2026, 1, 1), date(2026, 12, 31))
    muhurat = date(2026, 11, 8)
    assert windows == {muhurat: SessionWindow(at(muhurat, 14, 20), at(muhurat, 15, 30))}
    nfo = published_windows("NFO", muhurat, muhurat)[muhurat]
    assert nfo.close_ts == at(muhurat, 15, 40)
    old = date(2025, 10, 21)
    assert published_windows("NSE", old, old)[old].open_ts == at(old, 13, 45)
    assert published_windows("NCDEX", muhurat, muhurat) == {}
    assert session_windows(None, "CRYPTO", muhurat, muhurat, NOW) == {}  # type: ignore[arg-type]


def test_late_open_across_the_cache_is_an_exchange_event(db: Session) -> None:
    # Review finding 3: an MCX evening-only session on an exchange holiday.
    store(db, "CRUDEOIL", "MCX", "15m", DAY, (17, 0), (23, 30), 15)
    assert reference_windows(db, "MCX", DAY, DAY, NOW) == {}  # one symbol is not enough
    store(db, "MCXCOMDEX", "MCX_INDEX", "1m", DAY, (17, 0), (23, 30), 1)
    windows = reference_windows(db, "MCX", DAY, DAY, NOW)
    assert windows == {DAY: SessionWindow(at(DAY, 17, 0), at(DAY, 23, 30))}


def test_one_illiquid_symbol_does_not_make_a_half_day(db: Session) -> None:
    # Review findings 5 and 19: the illiquid stock stops at 12:30, the index
    # trades the full day, so the session is regular.
    store(db, "ILLIQUID", "NSE", "15m", DAY, (9, 15), (12, 30), 15)
    store(db, "NIFTY", "NSE_INDEX", "5m", DAY, (9, 15), (15, 30), 5)
    assert reference_windows(db, "NSE", DAY, DAY, NOW) == {}


def test_half_day_across_the_cache(db: Session) -> None:
    store(db, "RELIANCE", "NSE", "15m", DAY, (9, 15), (13, 0), 15)
    store(db, "NIFTY", "NSE_INDEX", "5m", DAY, (9, 15), (13, 0), 5)
    windows = reference_windows(db, "NFO", DAY, DAY, NOW)
    assert windows == {DAY: SessionWindow(at(DAY, 9, 15), at(DAY, 13, 0))}
    # Today's reference may simply not be refreshed yet: no half-day call.
    today_now = datetime.combine(DAY, time(14, 0), tzinfo=IST)
    assert reference_windows(db, "NSE", DAY, DAY, today_now) == {}


def test_published_window_wins_over_the_reference(db: Session) -> None:
    muhurat = date(2026, 11, 8)
    store(db, "RELIANCE", "NSE", "5m", muhurat, (14, 15), (15, 30), 5)
    store(db, "NIFTY", "NSE_INDEX", "5m", muhurat, (14, 15), (15, 30), 5)
    windows = session_windows(db, "NSE", muhurat - timedelta(days=1), muhurat, NOW)
    assert windows == {muhurat: SessionWindow(at(muhurat, 14, 20), at(muhurat, 15, 30))}
