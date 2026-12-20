"""Trading sessions derived from the bars the broker returned.

A session is the run of base bars that share a trading date. For every
exchange except CRYPTO that is the IST date: each of them opens and closes
within one IST date (MCX runs to 23:30 or 23:55 at the latest). CRYPTO never
closes, and OpenAlgo's crypto broker returns UTC-aligned candles (1h bars at
xx:30 IST, the D bar at 05:30 IST), so a CRYPTO session is the UTC calendar
day, anchored at 00:00 UTC like the exchange's own 4h, 12h and D candles.
A holiday (no bars) falls out of the data with no holiday calendar at all.

The hints below give the regular open and close per exchange in IST.
Exchange-level exceptions (a late-opening Muhurat session, a half-day, an
evening-only MCX session on an exchange holiday) cannot be told apart from an
illiquid symbol by looking at that symbol's own bars, so they come from
outside: the caller passes ``known`` session windows per date
(app/services/session_calendar.py builds them from a small table of
published special sessions and from the other instruments in the cache).

How a session's anchor (where its first custom bar starts) and close are
decided:

- Known window: the window's open and close replace the regular hours. The
  anchor is the window open when the first bar at or after it sits on the
  base grid counted from it, else the first such bar.
- Evening special session: no known window and the first bar is at or after
  the regular close (Muhurat trading in the evening). The anchor is the first
  bar and the close is the end of the last bar.
- Regular session: the first bar at or after the regular open sits on the
  base grid counted from the regular open. The anchor is the regular open,
  even if the very first base bars are missing (an illiquid symbol with no
  trade at 09:15 still gets bars at 09:15, 10:30, ...). Bars before the open
  (a pre-open 09:07 bar some brokers return) are folded into the first bar
  instead of moving the grid, as OpenAlgo's flattrade and groww adapters do.
- Off-grid session: no bar at or after the open sits on that grid (a broker
  that stamps hour bars at 09:00, 10:00, ...). The data wins and the anchor
  is the first bar.
- CRYPTO: anchor at 00:00 UTC, close 24 hours later.

The close of a regular session is the regular close, or the end of the last
bar if that is later (MCX in US summer time trades to 23:55). It is never
moved earlier because one symbol's bars stop early: an illiquid contract
whose last trade is at 13:30 did not see the market close at 13:45. A
session is in progress while it is today's and the clock is before the
latest close hint (known windows: before their close; evening special
sessions: before the end of the last bar plus a short grace).

Each decision uses only that session's own bars, its known window and the
clock, so loading more history or receiving new bars never changes an
earlier session.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final

from app.adapters.openalgo.exchanges import IST

DAY_SECONDS: Final = 86_400
# A session whose exchange-wide bars stop this much before the regular close
# is a half-day (session_calendar.py uses it on the reference series; a single
# symbol's bars never decide it).
HALF_DAY_SHORTFALL: Final = timedelta(minutes=60)
# A session whose exchange-wide first bar is this much after the regular open
# opened late (a Muhurat afternoon session, an MCX evening-only session).
LATE_OPEN_THRESHOLD: Final = timedelta(minutes=60)
# A special session (outside regular hours) has no known close; it counts as
# running until this long after its last bar.
SPECIAL_SESSION_GRACE: Final = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class SessionHint:
    """Regular IST hours of an exchange.

    ``close`` is the regular close; ``latest_close`` is the latest any
    contract of the segment trades (used only to decide whether today's
    session may still be running, so a running day is never taken as done).
    """

    open: time
    close: time
    latest_close: time
    always_open: bool = False


@dataclass(frozen=True, slots=True)
class SessionWindow:
    """Exchange-level hours of one session that differ from the regular hours.

    Epoch seconds; ``close_ts`` is exclusive (the end of the last bar).
    """

    open_ts: int
    close_ts: int


_EQUITY: Final = SessionHint(time(9, 15), time(15, 30), time(15, 30))
_FNO: Final = SessionHint(time(9, 15), time(15, 30), time(15, 45))
# USDINR closes at 17:00; cross-currency pairs trade until 19:30.
_CURRENCY: Final = SessionHint(time(9, 0), time(17, 0), time(19, 30))
# MCX closes at 23:30, or 23:55 while the US is on summer time.
_COMMODITY: Final = SessionHint(time(9, 0), time(23, 30), time(23, 55))
_NCDEX: Final = SessionHint(time(9, 0), time(17, 0), time(20, 0))
_CRYPTO: Final = SessionHint(time(0, 0), time(23, 59, 59), time(23, 59, 59), always_open=True)

SESSION_HINTS: Final[dict[str, SessionHint]] = {
    "NSE": _EQUITY,
    "BSE": _EQUITY,
    "NSE_INDEX": _EQUITY,
    "BSE_INDEX": _EQUITY,
    "NFO": _FNO,
    "BFO": _FNO,
    "CDS": _CURRENCY,
    "BCD": _CURRENCY,
    "MCX": _COMMODITY,
    "MCX_INDEX": _COMMODITY,
    "NCDEX": _NCDEX,
    "CRYPTO": _CRYPTO,
}


def hint_for(exchange: str) -> SessionHint:
    """Hours hint for ``exchange``; unknown exchanges get the NSE equity hours."""
    return SESSION_HINTS.get(exchange, _EQUITY)


@dataclass(frozen=True, slots=True)
class Session:
    """One trading session found in a run of base bars.

    ``start`` and ``stop`` index the sorted timestamps the session was built
    from (``stop`` exclusive). ``close_ts`` is exclusive: a custom bar whose
    nominal end is after it is truncated by the session end. Base bars
    before ``anchor_ts`` (pre-open) belong to the first custom bar.
    """

    day: date
    anchor_ts: int
    close_ts: int
    first_ts: int
    last_end_ts: int
    start: int
    stop: int
    special: bool
    in_progress: bool


def at_ist(day: date, moment: time) -> int:
    """Epoch seconds of ``moment`` (IST wall clock) on ``day``."""
    return int(datetime.combine(day, moment, tzinfo=IST).timestamp())


def ist_date(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(IST).date()


def utc_date(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=UTC).date()


def session_day(exchange: str, ts: int, hint: SessionHint | None = None) -> date:
    """The trading date ``ts`` belongs to: the UTC date for always-open markets."""
    hours = hint or hint_for(exchange)
    return utc_date(ts) if hours.always_open else ist_date(ts)


def session_day_bounds(
    exchange: str, day: date, hint: SessionHint | None = None
) -> tuple[int, int]:
    """[first, last] epoch second of trading date ``day`` (closed range)."""
    hours = hint or hint_for(exchange)
    if hours.always_open:
        start = int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())
    else:
        start = at_ist(day, time(0, 0))
    return start, start + DAY_SECONDS - 1


def split_sessions(
    timestamps: Sequence[int],
    *,
    base_seconds: int,
    exchange: str,
    now_ts: int,
    hint: SessionHint | None = None,
    known: Mapping[date, SessionWindow] | None = None,
) -> list[Session]:
    """Sessions in sorted, de-duplicated base bar ``timestamps`` (epoch seconds).

    ``base_seconds`` is the base bar length; ``now_ts`` is the clock used to
    decide whether today's session is still running. ``known`` maps trading
    dates to exchange-level session windows that override the regular hours
    (ignored for always-open markets).
    """
    if base_seconds <= 0:
        raise ValueError("base_seconds must be positive")
    hours = hint or hint_for(exchange)
    today = session_day(exchange, now_ts, hours)
    windows = known or {}
    sessions: list[Session] = []
    start = 0
    total = len(timestamps)
    while start < total:
        day = session_day(exchange, timestamps[start], hours)
        stop = start + 1
        while stop < total and session_day(exchange, timestamps[stop], hours) == day:
            stop += 1
        if hours.always_open:
            sessions.append(_open_session(timestamps, start, stop, day, base_seconds, now_ts))
        else:
            sessions.append(
                _session(
                    timestamps,
                    start,
                    stop,
                    day,
                    base_seconds,
                    hours,
                    today,
                    now_ts,
                    windows.get(day),
                )
            )
        start = stop
    return sessions


def _open_session(
    timestamps: Sequence[int], start: int, stop: int, day: date, base_seconds: int, now_ts: int
) -> Session:
    anchor, _last = session_day_bounds("CRYPTO", day, _CRYPTO)
    close = anchor + DAY_SECONDS
    first = timestamps[start]
    last_end = timestamps[stop - 1] + base_seconds
    return Session(day, anchor, close, first, last_end, start, stop, False, now_ts < close)


def _grid_anchor(
    timestamps: Sequence[int], start: int, stop: int, open_ts: int, base_seconds: int
) -> int:
    """``open_ts`` when the first bar at or after it is on the grid from it.

    Bars before ``open_ts`` (pre-open) do not move the grid. When no bar is
    at or after the open, or the first one is off the grid (a broker that
    stamps hour bars at 09:00, 10:00, ...), the data wins and the first bar
    is the anchor.
    """
    for index in range(start, stop):
        ts = timestamps[index]
        if ts >= open_ts:
            if (ts - open_ts) % base_seconds == 0:
                return open_ts
            break
    return timestamps[start]


def _session(
    timestamps: Sequence[int],
    start: int,
    stop: int,
    day: date,
    base_seconds: int,
    hours: SessionHint,
    today: date,
    now_ts: int,
    window: SessionWindow | None,
) -> Session:
    first = timestamps[start]
    last_end = timestamps[stop - 1] + base_seconds

    if window is not None:
        anchor = _grid_anchor(timestamps, start, stop, window.open_ts, base_seconds)
        close = max(window.close_ts, last_end)
        running = day == today and now_ts < close
        regular = window.open_ts == at_ist(day, hours.open) and window.close_ts == at_ist(
            day, hours.close
        )
        return Session(day, anchor, close, first, last_end, start, stop, not regular, running)

    regular_open = at_ist(day, hours.open)
    regular_close = at_ist(day, hours.close)

    if first >= regular_close:
        # Special session such as Muhurat trading: its own hours, from the data.
        running = day == today and now_ts < last_end + int(SPECIAL_SESSION_GRACE.total_seconds())
        return Session(day, first, last_end, first, last_end, start, stop, True, running)

    anchor = _grid_anchor(timestamps, start, stop, regular_open, base_seconds)
    running = day == today and now_ts < at_ist(day, hours.latest_close)
    close = max(regular_close, last_end)
    return Session(day, anchor, close, first, last_end, start, stop, False, running)
