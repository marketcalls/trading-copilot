"""Hand-built bars and lessons for the replay engine's tests.

The series is daily bars of a made-up symbol: a 30-bar rise, a 24-bar
balance range between 100 and 110 with repeated touches of both edges, then
a 20-bar rise again. With the default analysis preferences it yields one
balance zone (bars 35 to 53) and alternating swing highs and lows at the
range edges, so lessons can be written against geometry the tools produce.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.annotation import Annotation
from app.db.models.lesson import Lesson, LessonItem
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories import users as users_repo

SYMBOL = "TESTSYM"
EXCHANGE = "NSE"
DAY = 86_400
# 2026-03-02 00:00 IST, the stamp of a D bar.
START = 1_772_389_800
RANGE_PATTERN = (109.5, 104, 100.5, 106, 109.8, 103, 100.2, 107, 109.6, 102, 100.4, 105)


def bar_time(index: int) -> int:
    return START + index * DAY


def balance_series() -> list[dict[str, Any]]:
    """74 daily bars: rise, balance between 100 and 110, rise."""
    bars: list[dict[str, Any]] = []

    def add(o: float, h: float, low: float, c: float) -> None:
        bars.append(
            {
                "time": bar_time(len(bars)),
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": 1000.0,
            }
        )

    for i in range(30):
        c = 60 + i * 1.5 + (2 if i % 4 == 1 else 0) - (2 if i % 4 == 3 else 0)
        add(c - 0.5, c + 1, c - 1.5, c)
    for c in RANGE_PATTERN * 2:
        add(c, min(110.0, c + 0.5), max(100.0, c - 0.5), c)
    for i in range(20):
        c = 112 + i * 1.8 + (2 if i % 4 == 1 else 0) - (2 if i % 4 == 3 else 0)
        add(c - 0.5, c + 1, c - 1.5, c)
    return bars


def store_bars(
    db: Session,
    bars: Sequence[dict[str, Any]],
    *,
    symbol: str = SYMBOL,
    exchange: str = EXCHANGE,
    interval: str = "D",
    cover: bool = True,
) -> None:
    key = ohlcv_repo.SeriesKey(symbol, exchange, interval)
    ohlcv_repo.upsert_bars(
        db,
        key,
        [
            {
                "ts": b["time"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
                "oi": 0.0,
            }
            for b in bars
        ],
    )
    if bars and cover:
        # The real cache records what range it fetched; replay drops what is not covered.
        add_coverage(db, key, [(bars[0]["time"], bars[-1]["time"])])
    db.commit()


def add_coverage(
    db: Session, key: ohlcv_repo.SeriesKey, spans: Sequence[tuple[int, int]]
) -> None:
    """Coverage rows for ``spans`` of bar times, widened to whole IST days."""
    from app.adapters.openalgo.exchanges import ist_date, ist_day_end, ist_day_start

    ohlcv_repo.replace_coverage(
        db,
        key,
        [
            (ist_day_start(ist_date(start)), ist_day_end(ist_date(end)), True)
            for start, end in spans
        ],
    )


def make_user(db: Session, username: str = "admin") -> int:
    user = users_repo.create(db, username, "not-a-real-hash")
    db.commit()
    return user.id


def zone(left: int, right: int, high: float, low: float) -> dict[str, Any]:
    return {
        "tool": "zone",
        "semantic": "balance",
        "timeframe": "D",
        "points": [{"time": left, "price": high}, {"time": right, "price": low}],
    }


def hline(semantic: str, time: int, price: float) -> dict[str, Any]:
    return {
        "tool": "hline",
        "semantic": semantic,
        "timeframe": "D",
        "points": [{"time": time, "price": price}],
    }


def trendline(semantic: str, a: tuple[int, float], b: tuple[int, float]) -> dict[str, Any]:
    return {
        "tool": "trendline",
        "semantic": semantic,
        "timeframe": "D",
        "points": [{"time": a[0], "price": a[1]}, {"time": b[0], "price": b[1]}],
    }


@dataclass(frozen=True)
class Correction:
    """One reviewed drawing: the agent's proposal, what the user did, the final geometry."""

    kind: str  # accept, edit, chat_revision or reject
    before: dict[str, Any]
    after: dict[str, Any] | None = None


def make_lesson(
    db: Session,
    user_id: int,
    corrections: Sequence[Correction],
    *,
    as_of: int,
    symbol: str = SYMBOL,
    exchange: str = EXCHANGE,
    timeframe: str = "D",
    title: str = "Balance zone lesson",
    explanation: str | None = None,
    created_index: int = 0,
) -> str:
    """A lesson whose items review the given drawings; returns its id."""
    created = datetime.fromtimestamp(as_of, tz=UTC)
    created = created.replace(microsecond=created_index)
    lesson = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        explanation=explanation,
        chart_state={
            "schema": 2,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "as_of": datetime.fromtimestamp(as_of, tz=UTC).isoformat(),
            "annotations": [],
        },
        created_at=created,
        updated_at=created,
    )
    db.add(lesson)
    db.flush()
    for correction in corrections:
        before = {**correction.before, "status": "proposed", "version": 1}
        annotation = Annotation(
            id=str(uuid.uuid4()),
            user_id=user_id,
            symbol=symbol,
            exchange=exchange,
            timeframe=before["timeframe"],
            tool=before["tool"],
            semantic=before["semantic"],
            author="agent",
            status="proposed",
            points=before["points"],
        )
        db.add(annotation)
        db.flush()
        if correction.kind == "reject":
            after = {**before, "status": "rejected"}
        elif correction.kind == "accept":
            after = {**before, "status": "accepted"}
        else:
            after = {**(correction.after or before), "status": "edited"}
        db.add(
            LessonItem(
                lesson_id=lesson.id,
                kind=correction.kind,
                annotation_id=annotation.id,
                before=before,
                after=after,
                reason="too wide" if correction.kind == "reject" else None,
            )
        )
    db.commit()
    return lesson.id
