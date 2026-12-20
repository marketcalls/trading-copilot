"""OHLCV bars, coverage spans and the fetch log.

Timestamps are integer epoch seconds (UTC). Ranges are closed: [start, end].
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import FetchLog, OhlcvBar, OhlcvCoverage

# SQLite caps bound parameters per statement (32766 on modern builds); 11
# columns per row keeps a chunk of 500 rows well inside the limit.
_UPSERT_CHUNK = 500


class BarRow(TypedDict):
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    oi: float


@dataclass(frozen=True, slots=True)
class SeriesKey:
    symbol: str
    exchange: str
    interval: str


def upsert_bars(db: Session, key: SeriesKey, rows: Iterable[BarRow]) -> int:
    """Insert or replace bars for one series. Returns the number of rows written."""
    now = utcnow()
    payload = [
        {
            "symbol": key.symbol,
            "exchange": key.exchange,
            "interval": key.interval,
            "ts": int(row["ts"]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row.get("volume", 0.0) or 0.0),
            "oi": float(row.get("oi", 0.0) or 0.0),
            "fetched_at": now,
        }
        for row in rows
    ]
    for start in range(0, len(payload), _UPSERT_CHUNK):
        chunk = payload[start : start + _UPSERT_CHUNK]
        stmt = sqlite_insert(OhlcvBar).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["symbol", "exchange", "interval", "ts"],
            set_={
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": stmt.excluded.volume,
                "oi": stmt.excluded.oi,
                "fetched_at": stmt.excluded.fetched_at,
            },
        )
        db.execute(stmt)
    return len(payload)


def get_bars(
    db: Session,
    key: SeriesKey,
    start_ts: int | None = None,
    end_ts: int | None = None,
    *,
    limit: int | None = None,
    newest_first: bool = False,
) -> list[OhlcvBar]:
    stmt = select(OhlcvBar).where(
        OhlcvBar.symbol == key.symbol,
        OhlcvBar.exchange == key.exchange,
        OhlcvBar.interval == key.interval,
    )
    if start_ts is not None:
        stmt = stmt.where(OhlcvBar.ts >= start_ts)
    if end_ts is not None:
        stmt = stmt.where(OhlcvBar.ts <= end_ts)
    stmt = stmt.order_by(OhlcvBar.ts.desc() if newest_first else OhlcvBar.ts)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def count_bars(db: Session, key: SeriesKey) -> int:
    stmt = (
        select(func.count())
        .select_from(OhlcvBar)
        .where(
            OhlcvBar.symbol == key.symbol,
            OhlcvBar.exchange == key.exchange,
            OhlcvBar.interval == key.interval,
        )
    )
    return db.scalar(stmt) or 0


def has_bars(db: Session, key: SeriesKey, start_ts: int | None, end_ts: int | None) -> bool:
    """Whether any bar of the series lies in [start_ts, end_ts] (None = open end)."""
    stmt = select(OhlcvBar.ts).where(
        OhlcvBar.symbol == key.symbol,
        OhlcvBar.exchange == key.exchange,
        OhlcvBar.interval == key.interval,
    )
    if start_ts is not None:
        stmt = stmt.where(OhlcvBar.ts >= start_ts)
    if end_ts is not None:
        stmt = stmt.where(OhlcvBar.ts <= end_ts)
    return db.scalar(stmt.limit(1)) is not None


def reset_instrument(db: Session, symbol: str, exchange: str) -> tuple[int, int]:
    """Delete every cached bar and coverage span of one instrument, all intervals.

    Used when the broker's history no longer matches the cache (a split or
    bonus adjusted past prices). Returns (bars deleted, spans deleted).
    """
    bars = db.execute(
        delete(OhlcvBar).where(OhlcvBar.symbol == symbol, OhlcvBar.exchange == exchange)
    )
    spans = db.execute(
        delete(OhlcvCoverage).where(
            OhlcvCoverage.symbol == symbol, OhlcvCoverage.exchange == exchange
        )
    )
    return int(bars.rowcount or 0), int(spans.rowcount or 0)  # type: ignore[attr-defined]


def bars_as_dicts(bars: Sequence[OhlcvBar]) -> list[dict[str, Any]]:
    """Chart feed shape: {time, open, high, low, close, volume, oi}."""
    return [
        {
            "time": bar.ts,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "oi": bar.oi,
        }
        for bar in bars
    ]


# Coverage


def list_coverage(db: Session, key: SeriesKey) -> list[OhlcvCoverage]:
    stmt = (
        select(OhlcvCoverage)
        .where(
            OhlcvCoverage.symbol == key.symbol,
            OhlcvCoverage.exchange == key.exchange,
            OhlcvCoverage.interval == key.interval,
        )
        .order_by(OhlcvCoverage.start_ts)
    )
    return list(db.scalars(stmt))


def replace_coverage(
    db: Session, key: SeriesKey, spans: Iterable[tuple[int, int, bool]]
) -> list[OhlcvCoverage]:
    """Replace all coverage of a series with ``spans`` of (start, end, is_final).

    The caller merges spans first (see the ranges helpers); doing the replace
    in one flush keeps coverage consistent with the bars of the same
    transaction.
    """
    db.execute(
        delete(OhlcvCoverage).where(
            OhlcvCoverage.symbol == key.symbol,
            OhlcvCoverage.exchange == key.exchange,
            OhlcvCoverage.interval == key.interval,
        )
    )
    rows = [
        OhlcvCoverage(
            symbol=key.symbol,
            exchange=key.exchange,
            interval=key.interval,
            start_ts=start,
            end_ts=end,
            is_final=final,
        )
        for start, end, final in spans
    ]
    db.add_all(rows)
    db.flush()
    return rows


# Fetch log


def add_fetch_log(
    db: Session,
    key: SeriesKey,
    *,
    start_ts: int,
    end_ts: int,
    rows: int,
    status: str,
    duration_ms: int,
    error_type: str | None = None,
    request_id: str | None = None,
) -> FetchLog:
    entry = FetchLog(
        symbol=key.symbol,
        exchange=key.exchange,
        interval=key.interval,
        start_ts=start_ts,
        end_ts=end_ts,
        rows=rows,
        status=status,
        error_type=error_type,
        duration_ms=duration_ms,
        request_id=request_id,
    )
    db.add(entry)
    db.flush()
    return entry


def recent_fetch_logs(
    db: Session, *, limit: int = 50, since: datetime | None = None
) -> list[FetchLog]:
    stmt = select(FetchLog).order_by(FetchLog.at.desc(), FetchLog.id.desc()).limit(limit)
    if since is not None:
        stmt = stmt.where(FetchLog.at >= since)
    return list(db.scalars(stmt))
