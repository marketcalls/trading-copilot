"""A made-up weekly series with two balance ranges, and lessons judged against it.

Built for the Phase 8 replay tests: daily bars (what the OHLCV cache holds)
that resample into weekly bars with

* range A between 100 and 110, three touches of each edge (12 weeks), and
* range B between 250 and 260, only two touches of each edge (9 weeks),

each entered and left with a gap, so the balance detector sees them as
separate zones. With the default analysis preferences and
``balance_min_touches`` of 2 both ranges are zones, with 3 only range A,
with 4 or more neither. Lessons written against that geometry (three that
keep range A, one that rejects range B) then give a replay pass rate that
depends on the touch count alone: 75% at 2, 100% at 3, 25% at 4 or 5.

The geometry of each lesson is read from the replay engine itself
(app/services/skills/replay.py: cached bars and candidates), so the tests
never hard-code a timestamp the resampler might place differently.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.db.repositories import ohlcv as ohlcv_repo

IST = ZoneInfo("Asia/Kolkata")
SYMBOL = "WKBAL"
EXCHANGE = "NSE"
DAY = 86_400
# The Monday of the first week; the series then ends on Friday 2026-12-11.
FIRST_MONDAY = date(2025, 3, 31)
RANGE_A = (109.5, 104, 100.5, 106, 109.8, 103, 100.2, 107, 109.6, 102, 100.4, 105)
RANGE_B = (259.5, 254, 250.5, 256, 259.6, 253, 250.3, 255, 258)

Week = tuple[float, float, float, float]


def _trend(weeks: list[Week], start: float, count: int, *, gap_open: bool) -> None:
    for i in range(count):
        close = start + i * 6.0 + (3 if i % 4 == 1 else 0) - (3 if i % 4 == 3 else 0)
        opened = close - 3 if (gap_open and i == 0) else (weeks[-1][3] if weeks else close)
        weeks.append((opened, max(opened, close) + 2.0, min(opened, close) - 2.0, close))


def _range(weeks: list[Week], closes: Sequence[float], top: float, bottom: float) -> None:
    for k, close in enumerate(closes):
        # The first week gaps in: it opens at its own close, far from the trend.
        opened = close if k == 0 else weeks[-1][3]
        high = min(top, max(opened, close) + 0.5)
        low = max(bottom, min(opened, close) - 0.5)
        weeks.append((opened, high, low, close))


def weekly_bars() -> list[Week]:
    """(open, high, low, close) per week: trend, range A, trend, range B, trend."""
    weeks: list[Week] = []
    _trend(weeks, -170.0, 40, gap_open=False)
    _range(weeks, RANGE_A, 110.0, 100.0)
    _trend(weeks, 135.0, 16, gap_open=True)
    _range(weeks, RANGE_B, 260.0, 250.0)
    _trend(weeks, 285.0, 12, gap_open=True)
    return weeks


def daily_rows(weeks: Sequence[Week] | None = None) -> list[dict[str, Any]]:
    """OHLCV cache rows (Mon to Fri, stamped at IST midnight) that resample to ``weeks``."""
    out: list[dict[str, Any]] = []
    for k, (opened, high, low, close) in enumerate(weeks or weekly_bars()):
        monday = FIRST_MONDAY + timedelta(weeks=k)
        for d in range(5):
            day = monday + timedelta(days=d)
            ts = int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp())
            day_open = opened + (close - opened) * d / 5
            day_close = opened + (close - opened) * (d + 1) / 5
            day_high = max(day_open, day_close) + 0.2
            day_low = min(day_open, day_close) - 0.2
            # Tuesday makes the week's high and Thursday its low.
            if d == 1:
                day_high = high
            if d == 3:
                day_low = low
            day_high = max(min(day_high, high), day_open, day_close)
            day_low = min(max(day_low, low), day_open, day_close)
            out.append(
                {
                    "ts": ts,
                    "open": round(day_open, 2),
                    "high": round(day_high, 2),
                    "low": round(day_low, 2),
                    "close": round(day_close, 2),
                    "volume": 1000.0,
                    "oi": 0.0,
                }
            )
    return out


def store(db: Session) -> list[dict[str, Any]]:
    from app.adapters.openalgo.exchanges import ist_date, ist_day_end, ist_day_start

    rows = daily_rows()
    key = ohlcv_repo.SeriesKey(SYMBOL, EXCHANGE, "D")
    ohlcv_repo.upsert_bars(db, key, rows)
    # The real cache records the fetched range; replay drops periods it does not cover.
    first, last = int(rows[0]["ts"]), int(rows[-1]["ts"])
    ohlcv_repo.replace_coverage(
        db, key, [(ist_day_start(ist_date(first)), ist_day_end(ist_date(last)), True)]
    )
    db.commit()
    return rows


def last_day(rows: Sequence[dict[str, Any]]) -> int:
    return int(rows[-1]["ts"])


@dataclass(frozen=True)
class Ranges:
    """The two zones as the replay engine sees them at one lesson time."""

    a: dict[str, Any]
    b: dict[str, Any]


def zones_at(db: Session, as_of: int) -> Ranges:
    """Zone A (three touches) and zone B (two touches) at ``as_of``, from the replay engine."""
    from app.services.analysis.prefs import AnalysisPrefs
    from app.services.skills.replay import BarWindow, CachedBars, candidates_for

    window = CachedBars().read(db, SYMBOL, EXCHANGE, "W", as_of, AnalysisPrefs().analysis_bars)
    assert isinstance(window, BarWindow), window

    def zones(touches: int) -> list[Any]:
        found = candidates_for(
            window.bars,
            AnalysisPrefs(balance_min_touches=touches),
            {"zone"},
            symbol=SYMBOL,
            exchange=EXCHANGE,
            timeframe="W",
        )
        return [c.points for c in found.candidates]

    three, two = zones(3), zones(2)
    assert len(three) == 1 and len(two) == 2, (three, two)
    assert zones(4) == [], "no zone may have four touches on each edge"
    other = next(points for points in two if points != three[0])
    return Ranges(a=drawing(three[0]), b=drawing(other))


def drawing(points: Any) -> dict[str, Any]:
    (t1, high), (t2, low) = points
    return {
        "tool": "zone",
        "semantic": "balance",
        "timeframe": "W",
        "label": "Balance zone",
        "points": [{"time": int(t1), "price": float(high)}, {"time": int(t2), "price": float(low)}],
    }


def shifted(zone: dict[str, Any], price: float) -> dict[str, Any]:
    """The zone moved by ``price``: an agent proposal the user then corrected."""
    return {
        **zone,
        "points": [{**p, "price": round(p["price"] + price, 2)} for p in zone["points"]],
    }
