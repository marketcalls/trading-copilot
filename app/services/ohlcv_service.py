"""OHLCV cache: serve bars from SQLite and fetch only what is missing.

How a request is served (docs/phase0-research.md, section d, step 10):

Broker intervals (intraday and D)
- The requested [from, to] is widened to whole IST days (OpenAlgo reads
  start_date and end_date as IST dates) and clamped to today.
- Coverage spans say which day ranges were already fetched. Final spans are
  trusted; non-final spans are trusted until stale: the tail for 5 minutes
  (intraday, and D while its session may still be running), an interior
  retry span (see below) for 24 hours.
- Only the gaps are fetched, newest first, in chunks (365 days for D, 30 days
  for minute and hour bars, 5 days for second bars because they are dense).
  Each chunk's bars, its coverage and its fetch_log row are written in one
  transaction, so coverage never claims bars that are not stored.
- An error that concerns the whole series or connection (no key, auth,
  connection, timeout, rate limit) stops the request. An error tied to one
  range is logged and the next chunk is still fetched.
- A no_data answer still records coverage, so holidays and pre-listing
  ranges are never refetched. The exception is an empty answer for a long
  range in the middle of known history (bars cached on both sides): brokers
  do send transient empty answers, so that range stays non-final and is
  retried after 24 hours instead of becoming a permanent hole.
- The tail is today, plus the last session while today has no bars yet
  (before the open or on a holiday). It is stored non-final.
- Every refetch that follows cached final bars also asks for the last cached
  session (a sentinel overlap). If the broker's prices there differ from the
  cache, history was adjusted (split, bonus): every cached bar of that
  instrument is dropped and fetched again.

Resampled intervals (W and M, always built from D)
- The range is widened to whole weeks or months, D bars are loaded through
  the broker path above with chunks aligned to whole periods, and then
  aggregated. Periods whose D range could not be fetched are dropped and the
  result is marked partial, so a wrong aggregate is never served as complete.
- W and M are never taken from the broker: a broker period bar is stamped at
  the period start and the running one would freeze once that ts left the
  tail window, so building from D is the only way to keep it current.

Trading days come from the bars, never from a holiday calendar.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, cast

from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import DataGateway
from app.adapters.openalgo.normalise import rows_in_range
from app.db.models import OhlcvCoverage
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories import timeframes as timeframes_repo
from app.db.repositories.ohlcv import BarRow, SeriesKey
from app.services import ranges
from app.services.ranges import Span
from app.services.resample import (
    FRIDAY,
    SUNDAY,
    ResampleRule,
    period_end,
    period_start,
    resample_daily,
)

logger = logging.getLogger(__name__)

DAY: Final = 86_400  # IST has no DST, so every IST day is exactly this long
CHUNK_DAYS_CALENDAR: Final = 365
CHUNK_DAYS_INTRADAY: Final = 30
CHUNK_DAYS_SECONDS: Final = 5
INTRADAY_TAIL_TTL: Final = timedelta(minutes=5)
# Cap on how far back the tail reaches when the last bar is old (a long
# holiday or an illiquid symbol), so old days do not stay non-final.
TAIL_MAX_DAYS: Final = 4
# Refuse requests that would need more broker calls than this (about 25 s at
# 0.4 s per history call); the caller should narrow the range instead.
MAX_CHUNKS_PER_REQUEST: Final = 60

Clock = Callable[[], datetime]


class BarsRequestError(ValueError):
    """The request is invalid (bad symbol, interval, range). Maps to HTTP 400."""


@dataclass(slots=True)
class CacheStats:
    openalgo_calls: int = 0
    cache_hits: int = 0  # returned bars that were already cached before this request
    fetched_rows: int = 0
    no_data_ranges: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)

    def header_value(self) -> str:
        return (
            f"calls={self.openalgo_calls}; hits={self.cache_hits}; "
            f"fetched={self.fetched_rows}; no_data={self.no_data_ranges}; "
            f"errors={len(self.errors)}"
        )


@dataclass(slots=True)
class BarsResult:
    key: SeriesKey
    source: str  # "broker" or "resampled"
    from_ts: int
    to_ts: int
    bars: list[dict[str, Any]]  # chart feed: {time, open, high, low, close, volume, oi}
    stats: CacheStats
    last_incomplete: bool = False


@dataclass(frozen=True, slots=True)
class _Plan:
    source: str
    base_code: str | None


class OhlcvService:
    """Cache-first bar access. One instance per app (holds per-series locks)."""

    def __init__(self, gateway: DataGateway, *, clock: Clock | None = None) -> None:
        self._gateway = gateway
        self._clock = clock or (lambda: datetime.now(UTC))
        # One lock per series so two requests for the same bars do not both
        # fetch the same gap; different series still fetch concurrently
        # (the rate limiter spaces the actual calls).
        self._locks: dict[SeriesKey, asyncio.Lock] = {}

    async def get_bars(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        interval: str,
        from_ts: int,
        to_ts: int,
        *,
        request_id: str | None = None,
    ) -> BarsResult:
        key, from_ts, to_ts = validate_request(symbol, exchange, interval, from_ts, to_ts)
        plan = _plan_for(db, key.interval)
        now = self._clock()

        if plan.source == "resampled":
            return await self._resampled(db, key, from_ts, to_ts, now, request_id)

        stats = CacheStats()
        await self._ensure_cached(db, key, from_ts, to_ts, now, stats, request_id)
        bars = ohlcv_repo.get_bars(db, key, from_ts, to_ts)
        return BarsResult(
            key=key,
            source="broker",
            from_ts=from_ts,
            to_ts=to_ts,
            bars=ohlcv_repo.bars_as_dicts(bars),
            stats=stats,
        )

    async def _resampled(
        self,
        db: Session,
        key: SeriesKey,
        from_ts: int,
        to_ts: int,
        now: datetime,
        request_id: str | None,
    ) -> BarsResult:
        rule = cast(ResampleRule, key.interval)
        first = period_start(exchanges.ist_date(from_ts), rule)
        last = period_end(exchanges.ist_date(to_ts), rule)
        wide_from, wide_to = exchanges.ist_day_start(first), exchanges.ist_day_end(last)

        daily = SeriesKey(key.symbol, key.exchange, "D")
        stats = CacheStats()
        await self._ensure_cached(db, daily, wide_from, wide_to, now, stats, request_id)
        d_rows = [_bar_row(bar) for bar in ohlcv_repo.get_bars(db, daily, wide_from, wide_to)]
        week_end = SUNDAY if key.exchange == "CRYPTO" else FRIDAY
        resampled = resample_daily(
            d_rows, rule, today=exchanges.ist_today(now), week_last_weekday=week_end
        )
        bars = [
            {
                "time": row["ts"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": row["volume"],
                "oi": row["oi"],
            }
            for row in resampled
        ]
        return BarsResult(
            key=key,
            source="resampled",
            from_ts=wide_from,
            to_ts=wide_to,
            bars=bars,
            stats=stats,
            last_incomplete=bool(resampled) and not resampled[-1]["complete"],
        )

    async def _ensure_cached(
        self,
        db: Session,
        key: SeriesKey,
        from_ts: int,
        to_ts: int,
        now: datetime,
        stats: CacheStats,
        request_id: str | None,
    ) -> None:
        """Fetch the missing parts of [from_ts, to_ts] for a broker series."""
        today = exchanges.ist_today(now)
        first_day = exchanges.ist_date(from_ts)
        last_day = min(exchanges.ist_date(to_ts), today)
        if first_day > last_day:
            return  # entirely in the future: nothing exists yet
        window = Span(exchanges.ist_day_start(first_day), exchanges.ist_day_end(last_day))

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Coverage is read inside the lock: a request that held it may
            # have just filled the gap.
            coverage = ohlcv_repo.list_coverage(db, key)
            trusted = [(c.start_ts, c.end_ts) for c in coverage if not self._stale(c, key, now)]
            missing = ranges.gaps(window.start, window.end, trusted)
            chunks = [piece for gap in missing for piece in ranges.chunk(gap, _chunk_seconds(key))]
            if len(chunks) > MAX_CHUNKS_PER_REQUEST:
                raise BarsRequestError(
                    f"range needs {len(chunks)} OpenAlgo calls (limit "
                    f"{MAX_CHUNKS_PER_REQUEST}); request a shorter range"
                )

            fetched: list[Span] = []
            for piece in chunks:
                ok = await self._fetch_chunk(db, key, piece, now, stats, request_id)
                if not ok:
                    break  # the same failure would repeat for every later chunk
                fetched.append(piece)

        cached_before = ohlcv_repo.get_bars(db, key, from_ts, to_ts)
        stats.cache_hits += sum(
            1 for bar in cached_before if not any(s.covers(bar.ts) for s in fetched)
        )

    def _stale(self, row: OhlcvCoverage, key: SeriesKey, now: datetime) -> bool:
        if row.is_final:
            return False
        if exchanges.is_intraday(key.interval):
            return now - row.fetched_at > INTRADAY_TAIL_TTL
        return row.fetched_at < exchanges.last_session_close(key.exchange, now)

    async def _fetch_chunk(
        self,
        db: Session,
        key: SeriesKey,
        piece: Span,
        now: datetime,
        stats: CacheStats,
        request_id: str | None,
    ) -> bool:
        """Fetch one chunk and store it atomically. Returns False on failure."""
        start_day, end_day = exchanges.ist_date(piece.start), exchanges.ist_date(piece.end)
        started = time.perf_counter()
        status = "ok"
        rows: list[BarRow] = []
        error: GatewayError | None = None
        try:
            rows = await self._gateway.history(
                symbol=key.symbol,
                exchange=key.exchange,
                interval=key.interval,
                start_date=start_day,
                end_date=end_day,
            )
            rows = rows_in_range(rows, piece.start, piece.end)
            if not rows:
                status = "no_data"
        except GatewayError as exc:
            if exc.is_no_data:
                status = "no_data"
            else:
                status, error = "error", exc
        duration_ms = int((time.perf_counter() - started) * 1000)
        stats.openalgo_calls += 1

        try:
            if error is None:
                ohlcv_repo.upsert_bars(db, key, rows)
                db.flush()
                self._record_coverage(db, key, piece, now)
            ohlcv_repo.add_fetch_log(
                db,
                key,
                start_ts=piece.start,
                end_ts=piece.end,
                rows=len(rows),
                status=status,
                duration_ms=duration_ms,
                error_type=error.error_type if error else None,
                request_id=request_id,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

        if error is not None:
            stats.errors.append(error.to_dict())
            logger.warning(
                "History fetch failed for %s %s %s %s..%s: %s",
                key.symbol,
                key.exchange,
                key.interval,
                start_day,
                end_day,
                error,
            )
            return False
        stats.fetched_rows += len(rows)
        if status == "no_data":
            stats.no_data_ranges += 1
        return True

    def _record_coverage(self, db: Session, key: SeriesKey, piece: Span, now: datetime) -> None:
        """Merge ``piece`` into the series coverage, splitting off the tail."""
        tail_start = self._tail_start(db, key, now)
        old_rows = ohlcv_repo.list_coverage(db, key)
        old = [(r.start_ts, r.end_ts, r.is_final) for r in old_rows]

        spans = list(old)
        final_part = (piece.start, min(piece.end, tail_start - 1))
        tail_part = (max(piece.start, tail_start), piece.end)
        if final_part[0] <= final_part[1]:
            spans = ranges.replace_range(spans, final_part, is_final=True)
        if tail_part[0] <= tail_part[1]:
            spans = ranges.replace_range(spans, tail_part, is_final=False)
        merged = ranges.merge_coverage(spans)

        new_rows = ohlcv_repo.replace_coverage(db, key, merged)
        # replace_coverage stamps every row with "now". A tail span that was
        # not refetched must keep its old fetch time, or it would look fresh.
        for row in new_rows:
            if not row.is_final:
                row.fetched_at = _tail_fetched_at(row, old_rows, piece, now)
        db.flush()

    def _tail_start(self, db: Session, key: SeriesKey, now: datetime) -> int:
        today = exchanges.ist_today(now)
        latest = ohlcv_repo.get_bars(
            db, key, end_ts=int(now.timestamp()), limit=1, newest_first=True
        )
        floor = today - timedelta(days=TAIL_MAX_DAYS)
        day = today
        if latest:
            last_bar_day = exchanges.ist_date(latest[0].ts)
            if last_bar_day < today:
                # No bar today yet: the last session may still be revised.
                day = max(last_bar_day, floor)
        return exchanges.ist_day_start(day)


def validate_request(
    symbol: str, exchange: str, interval: str, from_ts: int, to_ts: int
) -> tuple[SeriesKey, int, int]:
    try:
        key = SeriesKey(
            exchanges.normalise_symbol(symbol),
            exchanges.normalise_exchange(exchange),
            exchanges.normalise_interval(interval),
        )
    except ValueError as exc:
        raise BarsRequestError(str(exc)) from exc
    try:
        start, end = int(from_ts), int(to_ts)
    except (TypeError, ValueError) as exc:
        raise BarsRequestError("from and to must be epoch seconds") from exc
    if start < 0 or end < 0:
        raise BarsRequestError("from and to must not be negative")
    if start > end:
        raise BarsRequestError("from must not be after to")
    return key, start, end


def _plan_for(db: Session, interval: str) -> _Plan:
    row = timeframes_repo.get_by_code(db, interval)
    if row is not None:
        if not row.available:
            raise BarsRequestError(
                f"{interval} is not available from the broker; run timeframe discovery again"
            )
        if row.source == "custom":
            raise BarsRequestError("custom timeframes are not supported yet")
        if row.source == "resampled" and row.base_code != "D":
            raise BarsRequestError(f"{interval} has an unsupported base {row.base_code}")
        return _Plan(row.source, row.base_code)
    if timeframes_repo.list_all(db):
        raise BarsRequestError(f"{interval} is not offered by the broker")
    # Discovery has not run yet. W and M via the broker API failed on the
    # reference install, so build them from D until discovery says otherwise.
    if interval in exchanges.RESAMPLABLE_FROM_D:
        return _Plan("resampled", "D")
    return _Plan("broker", None)


def _chunk_seconds(key: SeriesKey) -> int:
    if not exchanges.is_intraday(key.interval):
        return CHUNK_DAYS_CALENDAR * DAY
    if key.interval.endswith("s"):
        return CHUNK_DAYS_SECONDS * DAY
    return CHUNK_DAYS_INTRADAY * DAY


def _tail_fetched_at(
    row: OhlcvCoverage, old_rows: Sequence[OhlcvCoverage], piece: Span, now: datetime
) -> datetime:
    """Oldest fetch time among old tail spans still inside ``row`` (else now)."""
    times = []
    for old in old_rows:
        if old.is_final:
            continue
        leftover = ranges.subtract([(old.start_ts, old.end_ts)], [piece])
        if ranges.intersect(leftover, (row.start_ts, row.end_ts)):
            times.append(old.fetched_at)
    return min(times, default=now)


def _bar_row(bar: Any) -> BarRow:
    return BarRow(
        ts=bar.ts,
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        volume=bar.volume,
        oi=bar.oi,
    )


def default_range(interval: str, now: datetime, *, days: int | None = None) -> tuple[int, int]:
    """A sensible default [from, to] for a chart of ``interval`` ending now."""
    if days is None:
        days = 5 * 365 if interval in ("W", "M") else (365 if interval == "D" else 10)
    today: date = exchanges.ist_today(now)
    start = today - timedelta(days=days)
    return exchanges.ist_day_start(start), exchanges.ist_day_end(today)
