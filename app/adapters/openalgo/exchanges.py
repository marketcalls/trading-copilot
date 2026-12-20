"""Exchange and interval facts for OpenAlgo, plus IST calendar helpers.

The exchange and interval lists come from app.core.markets (one source of
truth). This module adds what only the OpenAlgo adapter and the cache need:
the order of interval groups in an ``intervals()`` answer, which intervals are
intraday, and session close hints per exchange.

Session times are hints only (docs/phase0-research.md, section b2): OpenAlgo's
calendar has holiday data for a few years only, so trading days are taken from
the bars that come back, never from a calendar.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, EXCHANGES, interval_unit

IST: Final = ZoneInfo("Asia/Kolkata")

VALID_EXCHANGES: Final[tuple[str, ...]] = EXCHANGES
ACCEPTED_INTERVALS: Final[tuple[str, ...]] = BROKER_INTERVALS

# Group names in an intervals() answer, in the order rows are listed.
INTERVAL_GROUPS: Final[tuple[str, ...]] = ("seconds", "minutes", "hours", "days", "weeks", "months")

_GROUP_BY_UNIT: Final[dict[str, str]] = {
    "second": "seconds",
    "minute": "minutes",
    "hour": "hours",
    "day": "days",
    "week": "weeks",
    "month": "months",
}

# Intervals whose bars are calendar days or longer. Everything else is intraday.
CALENDAR_INTERVALS: Final[frozenset[str]] = frozenset({"D", "W", "M", "Q", "Y"})

# Intervals that can be resampled on our side from D bars.
RESAMPLABLE_FROM_D: Final[tuple[str, ...]] = ("W", "M")

# Session close in IST, used only to decide when a cached D tail is stale.
# CRYPTO runs midnight to midnight IST, so its "close" is the end of the day.
SESSION_CLOSE_IST: Final[dict[str, time]] = {
    "NSE": time(15, 30),
    "BSE": time(15, 30),
    "NSE_INDEX": time(15, 30),
    "BSE_INDEX": time(15, 30),
    "NFO": time(15, 45),
    "BFO": time(15, 45),
    "CDS": time(17, 0),
    "BCD": time(17, 0),
    "NCDEX": time(17, 0),
    "MCX": time(23, 55),
    "MCX_INDEX": time(23, 55),
    "CRYPTO": time(23, 59, 59),
}

# Trading symbols as OpenAlgo spells them: INFY, NIFTY28MAR2422500CE,
# BTCUSDFUT, M&M, BAJAJ-AUTO. Upper-cased before use.
_SYMBOL: Final = re.compile(r"^[A-Z0-9&._-]{1,64}$")


def is_intraday(interval: str) -> bool:
    return interval not in CALENDAR_INTERVALS


def interval_group(code: str) -> str | None:
    """The intervals() group a code belongs to, or None for Q and Y."""
    unit, _ = interval_unit(code)
    return _GROUP_BY_UNIT.get(unit)


def interval_seconds(code: str) -> int:
    """Bar length in seconds for intraday codes; raises for calendar codes."""
    unit, multiplier = interval_unit(code)
    per_unit = {"second": 1, "minute": 60, "hour": 3600}
    if unit not in per_unit:
        raise ValueError(f"{code} is not an intraday interval")
    return per_unit[unit] * multiplier


def normalise_symbol(symbol: str) -> str:
    """Upper-case and validate a trading symbol. Raises ValueError."""
    value = (symbol or "").strip().upper()
    if not _SYMBOL.match(value):
        raise ValueError("symbol may contain only letters, digits and & . _ - (up to 64)")
    return value


def normalise_exchange(exchange: str) -> str:
    value = (exchange or "").strip().upper()
    if value not in VALID_EXCHANGES:
        raise ValueError(f"exchange must be one of {', '.join(VALID_EXCHANGES)}")
    return value


def normalise_interval(interval: str) -> str:
    """Accept SDK codes and the "1H" display spelling; reject the rest."""
    value = (interval or "").strip()
    if value.endswith("H") and value[:-1].isdigit():
        value = value[:-1] + "h"
    if value not in ACCEPTED_INTERVALS:
        raise ValueError(f"interval must be one of {' '.join(ACCEPTED_INTERVALS)}")
    if value in DB_ONLY_INTERVALS:
        raise ValueError(f"{value} needs OpenAlgo's local database and is not supported yet")
    return value


# IST calendar helpers. Bars and coverage use epoch seconds (UTC); trading
# dates are IST dates, which is how OpenAlgo's start_date/end_date are read.


def ist_date(ts: int) -> date:
    """IST calendar date of an epoch-second timestamp."""
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(IST).date()


def ist_day_start(day: date) -> int:
    """Epoch seconds of IST midnight at the start of ``day``."""
    return int(datetime.combine(day, time(0, 0), tzinfo=IST).timestamp())


def ist_day_end(day: date) -> int:
    """Epoch seconds of the last second of ``day`` in IST (closed ranges)."""
    return ist_day_start(day + timedelta(days=1)) - 1


def ist_today(now: datetime) -> date:
    return now.astimezone(IST).date()


def last_session_close(exchange: str, now: datetime) -> datetime:
    """The most recent session close (IST hint) at or before ``now``.

    Weekends and holidays are not known here, so on a non-trading day this
    still returns that day's nominal close. That can cause one extra D tail
    refetch, never a missed one.
    """
    close = SESSION_CLOSE_IST.get(exchange, time(15, 30))
    local = now.astimezone(IST)
    today_close = datetime.combine(local.date(), close, tzinfo=IST)
    if local >= today_close:
        return today_close
    return today_close - timedelta(days=1)
