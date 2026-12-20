"""Hand-built bar series for the analysis tests (generated in code, no network).

Every builder returns chart-feed bars ``{time, open, high, low, close,
volume}`` with UTC epoch-second times, oldest first. Prices are chosen so
each test can say exactly which bar must be a swing, which bars touch a
zone and where a breakout happens.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from datetime import date
from typing import Any

from app.adapters.openalgo import exchanges

# Monday 2026-01-05, IST midnight: daily bars step by one calendar day (the
# pure tools work on positions, so weekends need not be skipped).
DAY0 = exchanges.ist_day_start(date(2026, 1, 5))
DAY = 86_400
HOUR = 3_600


def ohlc_bars(
    rows: Sequence[tuple[float, float, float, float]],
    *,
    start: int = DAY0,
    step: int = DAY,
) -> list[dict[str, Any]]:
    """Bars from explicit (open, high, low, close) rows."""
    return [
        {
            "time": start + i * step,
            "open": float(o),
            "high": float(h),
            "low": float(lo),
            "close": float(c),
            "volume": 1000.0 + i,
        }
        for i, (o, h, lo, c) in enumerate(rows)
    ]


def hl_bars(
    highs: Sequence[float],
    lows: Sequence[float],
    *,
    closes: Sequence[float] | None = None,
    start: int = DAY0,
    step: int = DAY,
) -> list[dict[str, Any]]:
    """Bars from highs and lows; open and close at the middle unless closes are given."""
    rows = []
    for i, (h, lo) in enumerate(zip(highs, lows, strict=True)):
        mid = (h + lo) / 2
        close = closes[i] if closes is not None else mid
        rows.append((mid, h, lo, close))
    return ohlc_bars(rows, start=start, step=step)


def path_bars(
    turns: Sequence[float],
    *,
    legs: int = 5,
    wick: float = 0.5,
    start: int = DAY0,
    step: int = DAY,
) -> list[dict[str, Any]]:
    """A zigzag path through ``turns`` with ``legs`` bars per leg.

    Closes move linearly between turning points; each bar's high and low are
    the close plus and minus ``wick``, so the turning bars are the extremes.
    """
    closes: list[float] = [float(turns[0])]
    for a, b in itertools.pairwise(turns):
        for k in range(1, legs + 1):
            closes.append(a + (b - a) * k / legs)
    rows = []
    previous = closes[0]
    for close in closes:
        rows.append((previous, close + wick, close - wick, close))
        previous = close
    return ohlc_bars(rows, start=start, step=step)


def turn_indices(turns: Sequence[float], legs: int = 5) -> list[int]:
    """Bar index of each turning point built by ``path_bars``."""
    return [i * legs for i in range(len(turns))]


def constant(value: float, count: int) -> list[float | None]:
    return [value] * count
