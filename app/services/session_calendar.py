"""Exchange-level session windows that differ from the regular hours.

A late-opening session (Muhurat trading in the afternoon, an MCX evening-only
session on an exchange holiday) or a half-day is a property of the exchange.
One symbol's bars cannot show it: an illiquid option whose first trade is at
11:00 looks exactly like a session that opened at 11:00. So the windows come
from two exchange-level sources, never from the requested symbol alone:

1. Published special sessions (``PUBLISHED_SESSIONS``). OpenAlgo keeps the
   same facts in its market calendar (openalgo/database/market_calendar_db.py,
   AGPL-3.0 like this project); its seed data has holiday rows for a few years
   only and some are known to be wrong, so only sessions confirmed against the
   exchanges' own circulars are copied here.
2. The cache as a reference series. Every intraday series of the same
   exchange family already cached for that date is looked at (index series
   first). When at least ``MIN_REFERENCE_SYMBOLS`` symbols traded that day,
   their earliest bar and the end of their latest bar describe the session.
   A late first bar or an early last bar across all of them is an exchange
   event, not an illiquid symbol. Nothing is fetched for this: it costs a few
   indexed queries and no OpenAlgo calls.

A published session wins over the reference. Dates with regular hours get no
window, so sessions.split_sessions applies the regular rules to them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from app.adapters.openalgo import exchanges
from app.db.models import OhlcvBar, OhlcvCoverage
from app.services.sessions import (
    HALF_DAY_SHORTFALL,
    LATE_OPEN_THRESHOLD,
    SESSION_HINTS,
    SessionHint,
    SessionWindow,
    at_ist,
    hint_for,
)
from app.services.timeframe_rules import intraday_seconds

# Distinct symbols that must have traded on a date before the reference is
# trusted. With one symbol the reference would be that symbol's own bars.
MIN_REFERENCE_SYMBOLS: Final = 2
# Series looked at per request (index series first); enough to find a liquid
# one without scanning a large option universe.
REFERENCE_MAX_SERIES: Final = 12
_INDEX_EXCHANGES: Final[frozenset[str]] = frozenset({"NSE_INDEX", "BSE_INDEX", "MCX_INDEX"})
_IST_OFFSET: Final = 19_800  # IST is UTC+05:30 all year (no DST)
_DAY: Final = 86_400

_EQUITY_FNO: Final = ("NSE", "BSE", "NSE_INDEX", "BSE_INDEX", "NFO", "BFO")

# Published special sessions: date -> {exchange: (open, close)} in IST.
# - 2025-10-21 (Tuesday), Diwali Muhurat: equity and equity derivatives
#   traded 13:45 to 14:45 (NSE and BSE circulars).
# - 2026-11-08 (Sunday), Diwali Muhurat: 14:20 to 15:30, equity derivatives
#   to 15:40 (NSE, BSE and MCX circulars; MCX/TRD/590/2026), the timings
#   OpenAlgo's market calendar carries as MUHURAT_2026_SESSION.
PUBLISHED_SESSIONS: Final[dict[date, dict[str, tuple[time, time]]]] = {
    date(2025, 10, 21): {name: (time(13, 45), time(14, 45)) for name in _EQUITY_FNO},
    date(2026, 11, 8): {
        "NSE": (time(14, 20), time(15, 30)),
        "BSE": (time(14, 20), time(15, 30)),
        "NSE_INDEX": (time(14, 20), time(15, 30)),
        "BSE_INDEX": (time(14, 20), time(15, 30)),
        "NFO": (time(14, 20), time(15, 40)),
        "BFO": (time(14, 20), time(15, 40)),
        "CDS": (time(14, 20), time(15, 30)),
        "BCD": (time(14, 20), time(15, 30)),
        "MCX": (time(14, 20), time(15, 30)),
        "MCX_INDEX": (time(14, 20), time(15, 30)),
    },
}


def published_windows(exchange: str, first_day: date, last_day: date) -> dict[date, SessionWindow]:
    """Published special sessions of ``exchange`` between the two dates."""
    out: dict[date, SessionWindow] = {}
    for day, by_exchange in PUBLISHED_SESSIONS.items():
        hours = by_exchange.get(exchange)
        if hours is None or not first_day <= day <= last_day:
            continue
        out[day] = SessionWindow(at_ist(day, hours[0]), at_ist(day, hours[1]))
    return out


def family(exchange: str) -> tuple[str, ...]:
    """Exchanges that share ``exchange``'s regular open and close."""
    hint = hint_for(exchange)
    return tuple(
        name
        for name, other in SESSION_HINTS.items()
        if (other.open, other.close) == (hint.open, hint.close) and not other.always_open
    )


@dataclass(slots=True)
class _DayStats:
    symbols: set[str] = field(default_factory=set)
    first: int | None = None
    last_end: int | None = None

    def add(self, symbol: str, first: int, last_end: int) -> None:
        self.symbols.add(symbol)
        self.first = first if self.first is None else min(self.first, first)
        self.last_end = last_end if self.last_end is None else max(self.last_end, last_end)


def reference_windows(
    db: DbSession,
    exchange: str,
    first_day: date,
    last_day: date,
    now: datetime,
) -> dict[date, SessionWindow]:
    """Irregular sessions seen across the cached intraday series of the family."""
    hint = hint_for(exchange)
    if hint.always_open or first_day > last_day:
        return {}
    start = exchanges.ist_day_start(first_day)
    end = exchanges.ist_day_end(last_day)
    stats: dict[date, _DayStats] = {}
    for symbol, exch, interval in _reference_series(db, family(exchange), start, end):
        try:
            seconds = intraday_seconds(interval)
        except ValueError:
            continue  # an interval code this build does not know
        for day, first, last in _day_ranges(db, symbol, exch, interval, start, end):
            stats.setdefault(day, _DayStats()).add(symbol, first, last + seconds)
    today = exchanges.ist_today(now)
    out: dict[date, SessionWindow] = {}
    for day, day_stats in stats.items():
        window = _irregular(day, day_stats, hint, today)
        if window is not None:
            out[day] = window
    return out


def session_windows(
    db: DbSession, exchange: str, first_day: date, last_day: date, now: datetime
) -> dict[date, SessionWindow]:
    """Published windows over reference windows, for sessions.split_sessions."""
    if hint_for(exchange).always_open:
        return {}
    windows = reference_windows(db, exchange, first_day, last_day, now)
    windows.update(published_windows(exchange, first_day, last_day))
    return windows


def _irregular(
    day: date, stats: _DayStats, hint: SessionHint, today: date
) -> SessionWindow | None:
    if len(stats.symbols) < MIN_REFERENCE_SYMBOLS or stats.first is None:
        return None
    assert stats.last_end is not None  # noqa: S101  (set together with first)
    regular_open = at_ist(day, hint.open)
    regular_close = at_ist(day, hint.close)
    late = stats.first > regular_open + _seconds(LATE_OPEN_THRESHOLD)
    # Only a finished day can be called a half-day: today's reference series
    # may simply not be refreshed yet.
    early = day < today and stats.last_end < regular_close - _seconds(HALF_DAY_SHORTFALL)
    if not late and not early:
        return None
    open_ts = stats.first if late else regular_open
    close_ts = stats.last_end if early else max(regular_close, stats.last_end)
    return SessionWindow(open_ts, close_ts)


def _reference_series(
    db: DbSession, names: Iterable[str], start: int, end: int
) -> list[tuple[str, str, str]]:
    """Distinct intraday series of ``names`` with coverage inside [start, end]."""
    stmt = (
        select(OhlcvCoverage.symbol, OhlcvCoverage.exchange, OhlcvCoverage.interval)
        .where(
            OhlcvCoverage.exchange.in_(tuple(names)),
            OhlcvCoverage.interval.not_in(tuple(exchanges.CALENDAR_INTERVALS)),
            OhlcvCoverage.start_ts <= end,
            OhlcvCoverage.end_ts >= start,
        )
        .distinct()
    )
    rows = sorted(
        {(str(s), str(e), str(i)) for s, e, i in db.execute(stmt)},
        key=lambda r: (r[1] not in _INDEX_EXCHANGES, r[0], r[1], r[2]),
    )
    return rows[:REFERENCE_MAX_SERIES]


def _day_ranges(
    db: DbSession, symbol: str, exchange: str, interval: str, start: int, end: int
) -> list[tuple[date, int, int]]:
    """(IST date, first ts, last ts) per date of one series (primary key range scan)."""
    # Floor division renders as integer division on SQLite: one group per IST date.
    day_key = (OhlcvBar.ts + _IST_OFFSET) // _DAY
    stmt = (
        select(func.min(OhlcvBar.ts), func.max(OhlcvBar.ts))
        .where(
            OhlcvBar.symbol == symbol,
            OhlcvBar.exchange == exchange,
            OhlcvBar.interval == interval,
            OhlcvBar.ts >= start,
            OhlcvBar.ts <= end,
        )
        .group_by(day_key)
    )
    out = []
    for first, last in db.execute(stmt):
        if first is None or last is None:
            continue
        out.append((exchanges.ist_date(int(first)), int(first), int(last)))
    return out


def _seconds(delta: timedelta) -> int:
    return int(delta.total_seconds())
