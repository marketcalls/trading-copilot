"""Trading sessions derived from the bars the broker returned.

A session is the run of base bars that share an IST trading date. Every
exchange OpenAlgo serves opens and closes within one IST date (MCX runs to
23:30 or 23:55 at the latest), and CRYPTO, which never closes, is cut into
IST calendar days anchored at midnight. Splitting by date therefore never
merges two sessions, and a holiday (no bars) or a half-day (bars stop early)
falls out of the data with no holiday calendar at all. OpenAlgo's own
calendar has holiday data for a few years only (docs/phase0-research.md,
section b2), so it is used for hints only, as OpenAlgo's
services/agent/tools/trading_sessions.py does.

The hints below give the regular open and close per exchange in IST. How a
session's anchor (where its first custom bar starts) and close are decided:

- Regular session: the first bar falls inside the regular hours and sits on
  the base grid counted from the regular open. The anchor is the regular
  open, even if the very first base bars are missing (an illiquid symbol
  with no trade at 09:15 still gets bars at 09:15, 10:30, ...).
- Early or off-grid session: the first bar is before the regular open, or
  not on the grid from it. The data wins and the anchor is the first bar.
- Special session: the first bar is at or after the regular close (NSE
  Muhurat trading in the evening). The anchor is the first bar and the
  close is the end of the last bar.
- CRYPTO: anchor at IST midnight, close 24 hours later.

The close of a finished regular session is the regular close, or the end of
the last bar if that is later (MCX in US summer time trades to 23:55). If
the last bar ends well before the regular close (more than
HALF_DAY_SHORTFALL), the session is taken as a half-day that closed at its
last bar. A session is in progress while it is today's (IST) and the clock
is before the latest close hint (special sessions: before the end of the
last bar plus a short grace).

Each decision uses only that session's own bars and the clock, so loading
more history or receiving new bars never changes an earlier session.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final

from app.adapters.openalgo.exchanges import IST

DAY_SECONDS: Final = 86_400
# A finished regular session whose last bar ends this much before the
# regular close is a half-day (or a closed-early session), not a session
# with a few illiquid minutes at the end.
HALF_DAY_SHORTFALL: Final = timedelta(minutes=60)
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
    nominal end is after it is truncated by the session end.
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


def _at(day: date, moment: time) -> int:
    return int(datetime.combine(day, moment, tzinfo=IST).timestamp())


def ist_date(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(IST).date()


def split_sessions(
    timestamps: Sequence[int],
    *,
    base_seconds: int,
    exchange: str,
    now_ts: int,
    hint: SessionHint | None = None,
) -> list[Session]:
    """Sessions in sorted, de-duplicated base bar ``timestamps`` (epoch seconds).

    ``base_seconds`` is the base bar length; ``now_ts`` is the clock used to
    decide whether today's session is still running.
    """
    if base_seconds <= 0:
        raise ValueError("base_seconds must be positive")
    hours = hint or hint_for(exchange)
    today = ist_date(now_ts)
    sessions: list[Session] = []
    start = 0
    total = len(timestamps)
    while start < total:
        day = ist_date(timestamps[start])
        stop = start + 1
        while stop < total and ist_date(timestamps[stop]) == day:
            stop += 1
        sessions.append(_session(timestamps, start, stop, day, base_seconds, hours, today, now_ts))
        start = stop
    return sessions


def _session(
    timestamps: Sequence[int],
    start: int,
    stop: int,
    day: date,
    base_seconds: int,
    hours: SessionHint,
    today: date,
    now_ts: int,
) -> Session:
    first = timestamps[start]
    last_end = timestamps[stop - 1] + base_seconds

    if hours.always_open:
        anchor = _at(day, time(0, 0))
        close = anchor + DAY_SECONDS
        return Session(day, anchor, close, first, last_end, start, stop, False, now_ts < close)

    regular_open = _at(day, hours.open)
    regular_close = _at(day, hours.close)
    latest_close = _at(day, hours.latest_close)

    if first >= regular_close:
        # Special session such as Muhurat trading: its own hours, from the data.
        running = day == today and now_ts < last_end + int(SPECIAL_SESSION_GRACE.total_seconds())
        return Session(day, first, last_end, first, last_end, start, stop, True, running)

    on_grid = first >= regular_open and (first - regular_open) % base_seconds == 0
    anchor = regular_open if on_grid else first
    running = day == today and now_ts < latest_close
    close = max(regular_close, last_end)
    shortfall = int(HALF_DAY_SHORTFALL.total_seconds())
    if not running and last_end < regular_close - shortfall:
        close = last_end  # half-day: the data says the session closed early
    return Session(day, anchor, close, first, last_end, start, stop, False, running)
