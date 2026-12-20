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

Custom intervals (source "custom", user-defined: 75m, 2H, 2D, 2W, Q, ...)
- The stored rule (app/services/timeframe_rules.py) names the base. Base
  bars are loaded through the broker path above, so they share the cache
  with ordinary requests for that interval; custom bars themselves are never
  stored, they are rebuilt on every request (cheap, and always consistent
  with the base after an adjustment reset).
- Intraday customs widen the range to whole trading dates (IST dates; UTC
  dates for CRYPTO, whose candles are UTC-aligned), resample per session and
  return the bars that start inside the requested range. Exchange-level
  session windows (published special sessions, and late opens or half-days
  seen across the other cached instruments) come from
  app/services/session_calendar.py. Bars carry ``incomplete`` and
  ``session_truncated``.
- Day-or-longer customs take the W and M path: widen to whole periods,
  load D with period-aligned chunks, aggregate, and drop periods over a
  missing D range.
- In both cases bars over a range that could not be fetched are dropped and
  the result is marked partial.

Last bar: ``BarsResult.last_incomplete`` says whether the newest returned
bar may still change, for every kind of timeframe. A bar is final once the
cached data it was built from was fetched after the bar's end plus a short
settle grace (BAR_SETTLE_GRACE intraday, SESSION_CLOSE_GRACE for D), which
also covers a tail fetched just before the close.

Warm-up: ``warmup_bars`` asks for that many bars before ``from_ts`` (for
indicators that need history). The range is widened by an estimate of the
calendar time those bars need: from the session hours for intraday and D,
and directly from the period calendar for W, M and day-or-longer customs.
The start never goes before the history floor (``history_floor``, default
2000-01-01: the broker has no older data, and fetching empty decades would
waste rate-limited calls or exceed MAX_CHUNKS_PER_REQUEST). It is retried
once with a longer look-back if holidays ate into it, and a look-back that
needs too many calls is shortened to the longest that fits instead of
failing. ``BarsResult.warmup`` says how many returned bars come before the
window.

Trading days come from the bars, never from a holiday calendar.
"""

from __future__ import annotations

import asyncio
import logging
import math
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
from app.core.markets import DB_ONLY_INTERVALS, normalise_tf_code
from app.db.models import OhlcvBar, OhlcvCoverage, Timeframe
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories import timeframes as timeframes_repo
from app.db.repositories.ohlcv import BarRow, SeriesKey
from app.services import ranges
from app.services.ranges import Span
from app.services.resample import (
    BAR_SETTLE_GRACE,
    FRIDAY,
    SUNDAY,
    CalendarRule,
    ResampleRule,
    calendar_rule,
    period_end,
    period_start,
    resample_daily,
    resample_intraday,
)
from app.services.session_calendar import session_windows
from app.services.sessions import (
    SessionHint,
    at_ist,
    hint_for,
    session_day,
    session_day_bounds,
)
from app.services.timeframe_rules import (
    CustomPlan,
    TimeframeRuleError,
    intraday_seconds,
    parse_timeframe,
    plan_from_row,
)

logger = logging.getLogger(__name__)

DAY: Final = 86_400  # IST has no DST, so every IST day is exactly this long
CHUNK_DAYS_CALENDAR: Final = 365
CHUNK_DAYS_INTRADAY: Final = 30
CHUNK_DAYS_SECONDS: Final = 5
INTRADAY_TAIL_TTL: Final = timedelta(minutes=5)
# A D tail fetched while its session may still be running is refreshed on
# the intraday TTL. After the close hint plus this grace it is trusted until
# the next close.
SESSION_CLOSE_GRACE: Final = timedelta(minutes=15)
# Retry delay for an empty answer inside known history (see module doc).
INTERIOR_RETRY_TTL: Final = timedelta(hours=24)
# An empty answer for a range this short (calendar days) is explained by
# weekends and holidays, so it is trusted as final even inside history.
INTERIOR_MIN_DAYS: Final = 5
# Cap on how far back the tail reaches when the last bar is old (a long
# holiday or an illiquid symbol), so old days do not stay non-final.
TAIL_MAX_DAYS: Final = 4
# Sentinel overlap: look back at most this many days for a cached final bar
# to re-request with a refetch, and the close difference that means the
# broker adjusted its history (a split or bonus moves prices far more).
SENTINEL_MAX_DAYS: Final = 10
ADJUSTMENT_TOLERANCE: Final = 0.005
# Refuse requests that would need more broker calls than this (about 25 s at
# 0.4 s per history call); the caller should narrow the range instead.
MAX_CHUNKS_PER_REQUEST: Final = 60
# Upper bound for from/to: 2100-01-01. Anything later is a typo, and values
# past datetime's range would crash the IST helpers instead of failing a 400.
MAX_EPOCH: Final = 4_102_444_800
# Warm-up requests: an upper bound on bars before the window, and the
# safety factor on the estimated look-back (holidays, half-days).
MAX_WARMUP_BARS: Final = 5000
WARMUP_SLACK: Final = 1.25
WARMUP_RETRY_FACTOR: Final = 3
# Extra periods on a calendar look-back (W, M, customs): a week with no
# trading day, or a period split by the floor.
WARMUP_EXTRA_PERIODS: Final = 2
# Oldest date a warm-up look-back reaches by default. OpenAlgo's D history
# starts in 2001; asking for earlier years only returns no_data, one
# rate-limited call per year.
DEFAULT_HISTORY_FLOOR: Final = date(2000, 1, 1)

# Error types that concern the whole series or the connection: every later
# chunk would fail the same way, so the request stops. Any other error (an
# api_error, processing_error or http_error for one range) only skips that
# chunk.
_RANGE_ERRORS: Final[frozenset[str]] = frozenset({"api_error", "processing_error", "http_error"})
_AUTH_STATUS: Final[frozenset[int]] = frozenset({401, 403})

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
    source: str  # "broker", "resampled" or "custom"
    from_ts: int
    to_ts: int
    # Chart feed: {time, open, high, low, close, volume, oi}. Custom bars add
    # the flags incomplete and session_truncated.
    bars: list[dict[str, Any]]
    stats: CacheStats
    last_incomplete: bool = False
    # True when part of the range could not be fetched: the bars returned are
    # correct but some are missing (resampled periods over a gap are dropped).
    partial: bool = False
    # The cached series the bars were built from: the interval itself for
    # broker bars, D for W, M and day-or-longer customs, the base of an
    # intraday custom (for coverage displays).
    base_interval: str | None = None
    # How many of ``bars`` (at the start) lie before ``from_ts``: warm-up.
    warmup: int = 0


@dataclass(frozen=True, slots=True)
class _Plan:
    source: str
    base_code: str | None
    custom: CustomPlan | None = None


@dataclass(frozen=True, slots=True)
class _Outcome:
    """Result of one chunk fetch."""

    status: str  # "ok", "no_data", "error" or "adjusted"
    error: GatewayError | None = None

    @property
    def stored(self) -> bool:
        return self.status in ("ok", "no_data")


class _HistoryAdjusted(Exception):  # noqa: N818  (control flow, not an error)
    """The broker's history no longer matches the cache; restart the plan."""


class OhlcvService:
    """Cache-first bar access. One instance per app (holds per-series locks)."""

    def __init__(
        self,
        gateway: DataGateway,
        *,
        clock: Clock | None = None,
        history_floor: date | None = None,
    ) -> None:
        self._gateway = gateway
        self._clock = clock or (lambda: datetime.now(UTC))
        self._history_floor = history_floor or DEFAULT_HISTORY_FLOOR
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
        warmup_bars: int = 0,
    ) -> BarsResult:
        """Bars of ``interval`` for [from_ts, to_ts], oldest first.

        ``interval`` is any available timeframe code: broker ("15m", "1h",
        "D"), resampled ("W", "M") or custom ("75m", "2H", "2D", "Q"; the
        display spelling "2H" is accepted). ``warmup_bars`` adds up to that
        many bars before ``from_ts``. Raises BarsRequestError for an invalid
        or unavailable request; fetch errors are reported in ``stats``.
        """
        key, from_ts, to_ts, plan = resolve_request(db, symbol, exchange, interval, from_ts, to_ts)
        return await self._serve(db, key, plan, from_ts, to_ts, request_id, warmup_bars)

    async def preview_custom(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        plan: CustomPlan,
        from_ts: int,
        to_ts: int,
        *,
        request_id: str | None = None,
        warmup_bars: int = 0,
    ) -> BarsResult:
        """Bars for a custom plan that is not saved yet (the builder preview)."""
        key, from_ts, to_ts = _validate_common(symbol, exchange, plan.spec.code, from_ts, to_ts)
        _check_base(db, plan)
        return await self._serve(
            db, key, _Plan("custom", plan.base_code, plan), from_ts, to_ts, request_id, warmup_bars
        )

    async def _serve(
        self,
        db: Session,
        key: SeriesKey,
        plan: _Plan,
        from_ts: int,
        to_ts: int,
        request_id: str | None,
        warmup_bars: int,
    ) -> BarsResult:
        now = self._clock()
        warmup = _check_warmup(warmup_bars)
        if not warmup:
            return await self._dispatch(db, key, plan, from_ts, to_ts, now, request_id)

        window_from = _window_start(key, plan, from_ts)
        # A window that itself starts before the floor gets no warm-up.
        floor = min(window_from, exchanges.ist_day_start(self._history_floor))
        lookback = _warmup_lookback(key, plan, warmup, window_from)
        stats = CacheStats()
        result: BarsResult | None = None
        for attempt in range(2):
            start = max(floor, window_from - lookback)
            try:
                result = await self._dispatch(db, key, plan, start, to_ts, now, request_id)
            except BarsRequestError:
                if result is not None:
                    break  # the longer retry would need too many calls; keep the first
                result = await self._dispatch_within_budget(
                    db, key, plan, start, window_from, to_ts, now, request_id
                )
                _add_stats(stats, result.stats)
                break
            _add_stats(stats, result.stats)
            before = sum(1 for bar in result.bars if bar["time"] < window_from)
            if before >= warmup or attempt == 1 or start <= floor:
                break  # enough, or no older data can exist
            lookback *= WARMUP_RETRY_FACTOR
        assert result is not None  # noqa: S101  (the loop runs at least once)
        early = [bar for bar in result.bars if bar["time"] < window_from][-warmup:]
        inside = [bar for bar in result.bars if bar["time"] >= window_from]
        result.bars = early + inside
        result.warmup = len(early)
        result.from_ts = window_from
        result.stats = stats
        return result

    async def _dispatch_within_budget(
        self,
        db: Session,
        key: SeriesKey,
        plan: _Plan,
        start: int,
        window_from: int,
        to_ts: int,
        now: datetime,
        request_id: str | None,
    ) -> BarsResult:
        """The longest warm-up look-back that fits MAX_CHUNKS_PER_REQUEST.

        A refused request fails before any call is made (the chunk count is
        checked first), so halving the look-back costs only cache reads. The
        result carries fewer warm-up bars and the caller reports that,
        instead of turning an indicator request into a 400.
        """
        span = window_from - start
        error: BarsRequestError | None = None
        while True:
            span //= 2
            if span < DAY:
                span = 0
            try:
                return await self._dispatch(
                    db, key, plan, window_from - span, to_ts, now, request_id
                )
            except BarsRequestError as exc:
                error = error or exc
                if span == 0:
                    raise error from None

    async def _dispatch(
        self,
        db: Session,
        key: SeriesKey,
        plan: _Plan,
        from_ts: int,
        to_ts: int,
        now: datetime,
        request_id: str | None,
    ) -> BarsResult:
        if plan.source == "resampled":
            rule = cast(ResampleRule, key.interval)
            return await self._calendar(db, key, rule, from_ts, to_ts, now, request_id)
        if plan.source == "custom" and plan.custom is not None:
            spec = plan.custom.spec
            if spec.is_intraday:
                return await self._custom_intraday(
                    db, key, plan.custom, from_ts, to_ts, now, request_id
                )
            rule = calendar_rule(spec, exchange=key.exchange)
            return await self._calendar(db, key, rule, from_ts, to_ts, now, request_id, custom=True)

        stats = CacheStats()
        fetched = await self._ensure_cached(db, key, from_ts, to_ts, now, stats, request_id)
        bars = ohlcv_repo.get_bars(db, key, from_ts, to_ts)
        stats.cache_hits += _count_hits(bars, fetched)
        return BarsResult(
            key=key,
            source="broker",
            from_ts=from_ts,
            to_ts=to_ts,
            bars=ohlcv_repo.bars_as_dicts(bars),
            stats=stats,
            last_incomplete=bool(bars) and _broker_bar_forming(db, key, bars[-1].ts, now),
            partial=bool(stats.errors),
            base_interval=key.interval,
        )

    async def _custom_intraday(
        self,
        db: Session,
        key: SeriesKey,
        plan: CustomPlan,
        from_ts: int,
        to_ts: int,
        now: datetime,
        request_id: str | None,
    ) -> BarsResult:
        """Session-anchored intraday custom bars built from cached base bars."""
        base = SeriesKey(key.symbol, key.exchange, plan.base_code)
        today = exchanges.ist_today(now)
        # Sessions never cross a trading date, so whole dates give whole
        # sessions (UTC dates for CRYPTO, IST dates elsewhere).
        first_day = session_day(key.exchange, from_ts)
        last_day = session_day(key.exchange, to_ts)
        wide_from = session_day_bounds(key.exchange, first_day)[0]
        wide_to = session_day_bounds(key.exchange, last_day)[1]

        stats = CacheStats()
        fetched = await self._ensure_cached(db, base, wide_from, wide_to, now, stats, request_id)
        base_bars = ohlcv_repo.get_bars(db, base, wide_from, wide_to)
        stats.cache_hits += _count_hits(base_bars, fetched)

        rows = resample_intraday(
            [_bar_row(bar) for bar in base_bars],
            seconds=plan.spec.seconds,
            base_seconds=intraday_seconds(plan.base_code),
            exchange=key.exchange,
            now_ts=int(now.timestamp()),
            # Only a window that reaches the cache tail can end in a bar
            # whose base bars have not arrived yet.
            tail=wide_to >= self._tail_start(db, base, now),
            known=session_windows(db, key.exchange, first_day, last_day, now),
            data_as_of=_data_as_of(db, base, base_bars[-1].ts, now) if base_bars else None,
        )

        # A session whose base range is not covered was built from part of
        # its bars; serving it would show a wrong OHLC as if complete.
        uncovered = _uncovered(db, base, wide_from, min(wide_to, exchanges.ist_day_end(today)))
        kept = []
        dropped = 0
        for row in rows:
            if not from_ts <= row["ts"] <= to_ts:
                continue
            window = session_day_bounds(key.exchange, session_day(key.exchange, row["ts"]))
            if ranges.intersect(uncovered, window):
                dropped += 1
                continue
            kept.append(row)
        if dropped:
            logger.warning(
                "Dropped %d %s bars of %s %s built from incomplete %s data",
                dropped,
                key.interval,
                key.symbol,
                key.exchange,
                plan.base_code,
            )
        return BarsResult(
            key=key,
            source="custom",
            from_ts=from_ts,
            to_ts=to_ts,
            bars=[_custom_bar_dict(row) for row in kept],
            stats=stats,
            last_incomplete=bool(kept) and kept[-1]["incomplete"],
            partial=bool(stats.errors) or dropped > 0,
            base_interval=plan.base_code,
        )

    async def _calendar(
        self,
        db: Session,
        key: SeriesKey,
        rule: ResampleRule | CalendarRule,
        from_ts: int,
        to_ts: int,
        now: datetime,
        request_id: str | None,
        *,
        custom: bool = False,
    ) -> BarsResult:
        """Bars of a day or longer built from cached D bars (W, M and customs)."""
        today = exchanges.ist_today(now)
        first = period_start(exchanges.ist_date(from_ts), rule)
        last = period_end(exchanges.ist_date(to_ts), rule)
        wide_from, wide_to = exchanges.ist_day_start(first), exchanges.ist_day_end(last)

        daily = SeriesKey(key.symbol, key.exchange, "D")
        stats = CacheStats()
        fetched = await self._ensure_cached(
            db, daily, wide_from, wide_to, now, stats, request_id, align=rule
        )
        d_bars = ohlcv_repo.get_bars(db, daily, wide_from, wide_to)
        stats.cache_hits += _count_hits(d_bars, fetched)

        week_end = SUNDAY if key.exchange == "CRYPTO" else FRIDAY
        resampled = resample_daily(
            [_bar_row(bar) for bar in d_bars], rule, today=today, week_last_weekday=week_end
        )

        # Periods whose D range is not (yet) covered were built from part of
        # their sessions. Serving them would show a wrong OHLC and volume as
        # if complete, so they are dropped and the result marked partial.
        uncovered = _uncovered(db, daily, wide_from, min(wide_to, exchanges.ist_day_end(today)))
        kept = []
        for row in resampled:
            p_first = period_start(exchanges.ist_date(row["ts"]), rule)
            p_last = min(period_end(p_first, rule), today)
            window = (exchanges.ist_day_start(p_first), exchanges.ist_day_end(p_last))
            if ranges.intersect(uncovered, window):
                continue
            kept.append(row)
        dropped = len(resampled) - len(kept)
        if dropped:
            logger.warning(
                "Dropped %d %s periods of %s %s built from incomplete D data",
                dropped,
                key.interval,
                key.symbol,
                key.exchange,
            )

        bars: list[dict[str, Any]] = []
        for row in kept:
            bar: dict[str, Any] = {
                "time": row["ts"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": row["volume"],
                "oi": row["oi"],
            }
            if custom:
                # Day-or-longer bars follow trading days, never a session end.
                bar |= {"incomplete": not row["complete"], "session_truncated": False}
            bars.append(bar)
        return BarsResult(
            key=key,
            source="custom" if custom else "resampled",
            from_ts=wide_from,
            to_ts=wide_to,
            bars=bars,
            stats=stats,
            last_incomplete=bool(kept) and not kept[-1]["complete"],
            partial=bool(stats.errors) or dropped > 0,
            base_interval="D",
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
        *,
        align: ResampleRule | CalendarRule | None = None,
    ) -> list[Span]:
        """Fetch the missing parts of [from_ts, to_ts] for a broker series.

        Returns the spans fetched during this call (for cache-hit counting).
        ``align`` cuts D chunks at whole weeks or months, so a failed chunk
        never leaves half a period behind.
        """
        today = exchanges.ist_today(now)
        first_day = exchanges.ist_date(from_ts)
        last_day = min(exchanges.ist_date(to_ts), today)
        if first_day > last_day:
            return []  # entirely in the future: nothing exists yet
        window = Span(exchanges.ist_day_start(first_day), exchanges.ist_day_end(last_day))

        fetched: list[Span] = []
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # At most one restart: after an adjustment reset the cache of
            # this instrument is empty, so no sentinel can fire again.
            for attempt in range(2):
                try:
                    await self._fill_gaps(
                        db, key, window, now, stats, request_id, align, fetched, attempt
                    )
                    break
                except _HistoryAdjusted:
                    fetched.clear()
        return fetched

    async def _fill_gaps(
        self,
        db: Session,
        key: SeriesKey,
        window: Span,
        now: datetime,
        stats: CacheStats,
        request_id: str | None,
        align: ResampleRule | CalendarRule | None,
        fetched: list[Span],
        attempt: int,
    ) -> None:
        # Coverage is read inside the lock: a request that held it may have
        # just filled the gap.
        coverage = ohlcv_repo.list_coverage(db, key)
        tail_start = self._tail_start(db, key, now)
        trusted = [
            (c.start_ts, c.end_ts) for c in coverage if not self._stale(db, c, key, now, tail_start)
        ]
        missing = ranges.gaps(window.start, window.end, trusted)
        chunks = [piece for gap in missing for piece in _chunks(gap, key, align)]
        if len(chunks) > MAX_CHUNKS_PER_REQUEST:
            raise BarsRequestError(
                f"range needs {len(chunks)} OpenAlgo calls (limit "
                f"{MAX_CHUNKS_PER_REQUEST}); request a shorter range"
            )

        # Newest first: the recent data matters most, and the tail logic
        # then sees the true latest bar before older chunks are recorded.
        for piece in sorted(chunks, reverse=True):
            outcome = await self._fetch_chunk(
                db, key, piece, now, stats, request_id, sentinel=attempt == 0
            )
            if outcome.status == "adjusted":
                raise _HistoryAdjusted
            if outcome.stored:
                fetched.append(piece)
            elif outcome.error is not None and _stops_request(outcome.error):
                break

    def _stale(
        self, db: Session, row: OhlcvCoverage, key: SeriesKey, now: datetime, tail_start: int
    ) -> bool:
        if row.is_final:
            return False
        age = now - row.fetched_at
        if row.end_ts < tail_start and not ohlcv_repo.has_bars(db, key, row.start_ts, row.end_ts):
            # An interior retry span: an empty answer inside known history.
            return age > INTERIOR_RETRY_TTL
        if exchanges.is_intraday(key.interval):
            return age > INTRADAY_TAIL_TTL
        return _daily_tail_stale(key.exchange, row.fetched_at, now)

    async def _fetch_chunk(
        self,
        db: Session,
        key: SeriesKey,
        piece: Span,
        now: datetime,
        stats: CacheStats,
        request_id: str | None,
        *,
        sentinel: bool = True,
    ) -> _Outcome:
        """Fetch one chunk and store it atomically."""
        start_day, end_day = exchanges.ist_date(piece.start), exchanges.ist_date(piece.end)
        anchors = self._sentinel_bars(db, key, piece) if sentinel else []
        request_start = exchanges.ist_date(anchors[0].ts) if anchors else start_day

        started = time.perf_counter()
        status = "ok"
        rows: list[BarRow] = []
        answer: list[BarRow] = []
        error: GatewayError | None = None
        try:
            answer = await self._gateway.history(
                symbol=key.symbol,
                exchange=key.exchange,
                interval=key.interval,
                start_date=request_start,
                end_date=end_day,
            )
            rows = rows_in_range(answer, piece.start, piece.end)
            if not rows:
                status = "no_data"
        except GatewayError as exc:
            if exc.is_no_data:
                status = "no_data"
            else:
                status, error = "error", exc
        duration_ms = int((time.perf_counter() - started) * 1000)
        stats.openalgo_calls += 1

        if anchors and error is None and _history_adjusted(anchors, answer):
            self._reset_instrument(db, key, piece, duration_ms, len(answer), request_id)
            return _Outcome("adjusted")

        final = True
        if status == "no_data" and self._interior(db, key, piece):
            # Brokers do send transient empty answers inside live history; a
            # final no_data here would be a permanent hole, so retry later.
            final = False
            logger.warning(
                "Empty answer inside known history for %s %s %s %s..%s; will retry in %s",
                key.symbol,
                key.exchange,
                key.interval,
                start_day,
                end_day,
                INTERIOR_RETRY_TTL,
            )

        try:
            if error is None:
                ohlcv_repo.upsert_bars(db, key, rows)
                db.flush()
                self._record_coverage(db, key, piece, now, final=final)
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
            return _Outcome("error", error)
        stats.fetched_rows += len(rows)
        if status == "no_data":
            stats.no_data_ranges += 1
        return _Outcome(status)

    def _sentinel_bars(self, db: Session, key: SeriesKey, piece: Span) -> list[OhlcvBar]:
        """Cached final bars from the last cached session before ``piece``.

        Re-requesting them alongside the chunk shows whether the broker has
        since adjusted its history. Only bars inside final coverage count:
        a tail bar may legitimately change.
        """
        floor = piece.start - SENTINEL_MAX_DAYS * DAY
        latest = ohlcv_repo.get_bars(db, key, floor, piece.start - 1, limit=1, newest_first=True)
        if not latest:
            return []
        day_start = exchanges.ist_day_start(exchanges.ist_date(latest[0].ts))
        final = [(c.start_ts, c.end_ts) for c in ohlcv_repo.list_coverage(db, key) if c.is_final]
        bars = ohlcv_repo.get_bars(db, key, day_start, piece.start - 1)
        return [bar for bar in bars if any(s <= bar.ts <= e for s, e in final)]

    def _reset_instrument(
        self,
        db: Session,
        key: SeriesKey,
        piece: Span,
        duration_ms: int,
        rows: int,
        request_id: str | None,
    ) -> None:
        try:
            bars, spans = ohlcv_repo.reset_instrument(db, key.symbol, key.exchange)
            ohlcv_repo.add_fetch_log(
                db,
                key,
                start_ts=piece.start,
                end_ts=piece.end,
                rows=rows,
                status="adjusted",
                duration_ms=duration_ms,
                request_id=request_id,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        logger.warning(
            "History adjusted for %s %s (cached prices differ from the broker's); "
            "cache reset: %d bars and %d coverage spans dropped across all intervals",
            key.symbol,
            key.exchange,
            bars,
            spans,
        )

    def _interior(self, db: Session, key: SeriesKey, piece: Span) -> bool:
        """An empty answer that cannot be explained by holidays or listing.

        True for a long range with cached bars both before and after it.
        Leading ranges (before the first known bar: pre-listing) and short
        ranges (weekends, holidays) are not interior.
        """
        if piece.length < INTERIOR_MIN_DAYS * DAY:
            return False
        return ohlcv_repo.has_bars(db, key, None, piece.start - 1) and ohlcv_repo.has_bars(
            db, key, piece.end + 1, None
        )

    def _record_coverage(
        self, db: Session, key: SeriesKey, piece: Span, now: datetime, *, final: bool = True
    ) -> None:
        """Merge ``piece`` into the series coverage, splitting off the tail."""
        old_rows = ohlcv_repo.list_coverage(db, key)
        spans = [(r.start_ts, r.end_ts, r.is_final) for r in old_rows]

        if final:
            tail_start = self._tail_start(db, key, now)
            final_part = (piece.start, min(piece.end, tail_start - 1))
            tail_part = (max(piece.start, tail_start), piece.end)
        else:
            final_part = (1, 0)  # empty
            tail_part = (piece.start, piece.end)
        if final_part[0] <= final_part[1]:
            spans = ranges.replace_range(spans, final_part, is_final=True)
        if tail_part[0] <= tail_part[1]:
            spans = ranges.replace_range(spans, tail_part, is_final=False)
        merged = ranges.merge_coverage(spans)

        new_rows = ohlcv_repo.replace_coverage(db, key, merged)
        # replace_coverage stamps every row with "now". A non-final span that
        # was not refetched must keep its old fetch time, or it would look fresh.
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
    """Validate a request for a broker interval (custom codes are not accepted here)."""
    try:
        code = exchanges.normalise_interval(interval)
    except ValueError as exc:
        raise BarsRequestError(str(exc)) from exc
    return _validate_common(symbol, exchange, code, from_ts, to_ts)


def _validate_common(
    symbol: str, exchange: str, code: str, from_ts: int, to_ts: int
) -> tuple[SeriesKey, int, int]:
    """Check symbol, exchange and range; ``code`` is an already validated interval."""
    try:
        key = SeriesKey(
            exchanges.normalise_symbol(symbol), exchanges.normalise_exchange(exchange), code
        )
    except ValueError as exc:
        raise BarsRequestError(str(exc)) from exc
    try:
        start, end = int(from_ts), int(to_ts)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BarsRequestError("from and to must be epoch seconds") from exc
    if start < 0 or end < 0:
        raise BarsRequestError("from and to must not be negative")
    if start > MAX_EPOCH or end > MAX_EPOCH:
        raise BarsRequestError("from and to must be before 2100-01-01")
    if start > end:
        raise BarsRequestError("from must not be after to")
    return key, start, end


def resolve_request(
    db: Session, symbol: str, exchange: str, interval: str, from_ts: int, to_ts: int
) -> tuple[SeriesKey, int, int, _Plan]:
    """Validate a request and decide how its bars are built.

    A custom row is looked up first (by the code as typed and by its
    canonical spelling, so "2H" and "120m" find "2h"); anything else must be
    a broker interval the history endpoint accepts.
    """
    row = _custom_row(db, interval)
    if row is None:
        key, start, end = validate_request(symbol, exchange, interval, from_ts, to_ts)
        return key, start, end, _plan_for(db, key.interval)
    if not row.available:
        raise BarsRequestError(
            f"custom timeframe {row.display} is unavailable: its base {row.base_code} "
            "is not offered by the broker"
        )
    try:
        plan = plan_from_row(row.code, row.base_code, row.rule_json)
    except TimeframeRuleError as exc:
        raise BarsRequestError(str(exc)) from exc
    _check_base(db, plan)
    key, start, end = _validate_common(symbol, exchange, row.code, from_ts, to_ts)
    return key, start, end, _Plan("custom", plan.base_code, plan)


def _custom_row(db: Session, interval: str) -> Timeframe | None:
    text = normalise_tf_code(interval or "")
    row = timeframes_repo.get_by_code(db, text) if text else None
    if row is None and text:
        try:
            canonical = parse_timeframe(text).code
        except TimeframeRuleError:
            return None
        if canonical != text:
            row = timeframes_repo.get_by_code(db, canonical)
    return row if row is not None and row.source == "custom" else None


def _check_base(db: Session, plan: CustomPlan) -> None:
    """The base of a custom plan must still be an available broker interval.

    Before the first discovery the table is empty and nothing is known, so
    the base is trusted (the same rule as for broker intervals).
    """
    base = timeframes_repo.get_by_code(db, plan.base_code)
    if base is None and not timeframes_repo.list_all(db):
        return
    if base is None or not base.available or base.source != "broker":
        raise BarsRequestError(
            f"{plan.spec.display} is built from {plan.base_code}, which the broker "
            "does not offer now; run timeframe discovery again"
        )


def _plan_for(db: Session, interval: str) -> _Plan:
    row = timeframes_repo.get_by_code(db, interval)
    if row is not None:
        if not row.available:
            raise BarsRequestError(
                f"{interval} is not available from the broker; run timeframe discovery again"
            )
    elif timeframes_repo.list_all(db):
        raise BarsRequestError(f"{interval} is not offered by the broker")
    # W and M are always built from D, even if an older discovery stored them
    # as broker rows (see the module doc for why broker W and M go stale).
    if interval in exchanges.RESAMPLABLE_FROM_D:
        return _Plan("resampled", "D")
    if row is not None and row.source == "resampled":
        raise BarsRequestError(f"{interval} has an unsupported base {row.base_code}")
    return _Plan("broker", None)


def _check_warmup(value: int) -> int:
    try:
        bars = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BarsRequestError("warmup_bars must be a whole number") from exc
    if not 0 <= bars <= MAX_WARMUP_BARS:
        raise BarsRequestError(f"warmup_bars must be between 0 and {MAX_WARMUP_BARS}")
    return bars


def _window_start(key: SeriesKey, plan: _Plan, from_ts: int) -> int:
    """Where the bars of a request without warm-up start (periods widen it)."""
    if plan.source == "resampled":
        rule = cast(ResampleRule, key.interval)
        return exchanges.ist_day_start(period_start(exchanges.ist_date(from_ts), rule))
    if plan.custom is not None and not plan.custom.spec.is_intraday:
        rule_ = calendar_rule(plan.custom.spec, exchange=key.exchange)
        return exchanges.ist_day_start(period_start(exchanges.ist_date(from_ts), rule_))
    return from_ts


def _period_rule(key: SeriesKey, plan: _Plan) -> CalendarRule | None:
    """The calendar rule of W, M and day-or-longer customs; None otherwise."""
    if plan.source == "resampled":
        return CalendarRule("week" if key.interval == "W" else "month")
    if plan.custom is not None and not plan.custom.spec.is_intraday:
        return calendar_rule(plan.custom.spec, exchange=key.exchange)
    return None


def _warmup_lookback(key: SeriesKey, plan: _Plan, bars: int, window_from: int) -> int:
    """Calendar seconds that should hold ``bars`` bars before ``window_from``.

    Period timeframes (W, M, nD, nW, Q, Y) count whole periods back on their
    own calendar, so a quarter is a quarter rather than an estimate of its
    sessions. Day units lose bars to holidays and get WARMUP_SLACK. Intraday
    and D use sessions per bar from the hours hint, with the 7/5 factor and
    WARMUP_SLACK for weekends and holidays. The caller clamps the result to
    the history floor and retries once with a longer look-back if it falls
    short.
    """
    hint = hint_for(key.exchange)
    trading_week = 7 if hint.always_open else 5
    rule = _period_rule(key, plan)
    if rule is not None:
        extra = WARMUP_EXTRA_PERIODS
        if rule.unit == "day":
            extra += math.ceil(bars * (WARMUP_SLACK - 1))
        index = rule.index(exchanges.ist_date(window_from)) - bars - extra
        try:
            first = rule.first_day(index)
        except (ValueError, OverflowError):
            return window_from  # before year 1: all history, the floor clamps it
        return max(0, window_from - exchanges.ist_day_start(first))
    if plan.custom is not None:
        sessions = _sessions_for(bars, plan.custom.spec.seconds, hint)
    elif exchanges.is_intraday(key.interval):
        sessions = _sessions_for(bars, intraday_seconds(key.interval), hint)
    else:
        sessions = bars
    days = sessions * 7 / trading_week * WARMUP_SLACK + 7
    return int(days) * DAY


def _sessions_for(bars: int, seconds: int, hint: SessionHint) -> int:
    if hint.always_open:
        session_seconds = DAY
    else:
        opened = hint.open.hour * 3600 + hint.open.minute * 60
        closed = hint.close.hour * 3600 + hint.close.minute * 60
        session_seconds = max(closed - opened, 3600)
    per_session = max(1, -(-session_seconds // seconds))
    return -(-bars // per_session)


def _data_as_of(db: Session, key: SeriesKey, ts: int, now: datetime) -> int:
    """When the cached bar at ``ts`` was fetched (epoch seconds).

    A bar inside final coverage is settled history: "now". A bar in a tail
    span carries that span's fetch time. No coverage at all (bars stored by
    other means) counts as now.
    """
    for row in ohlcv_repo.list_coverage(db, key):
        if row.start_ts <= ts <= row.end_ts:
            if row.is_final:
                break
            return int(row.fetched_at.timestamp())
    return int(now.timestamp())


def _broker_bar_forming(db: Session, key: SeriesKey, ts: int, now: datetime) -> bool:
    """Whether the broker bar at ``ts`` may still change.

    True while the cached copy was fetched before the bar's end plus a
    settle grace: during the bar, and for a tail fetched shortly before it
    ended. An intraday bar ends at its nominal end, or at the regular close
    when that comes first (the 15:15 1h bar on NSE ends at 15:30). A D bar
    ends at the latest close of its segment (24 hours after its start for
    markets that never close).
    """
    hint = hint_for(key.exchange)
    if exchanges.is_intraday(key.interval):
        end = ts + intraday_seconds(key.interval)
        if not hint.always_open:
            close = at_ist(exchanges.ist_date(ts), hint.close)
            if ts < close:
                end = min(end, close)
        grace = BAR_SETTLE_GRACE
    elif hint.always_open:
        end = ts + DAY
        grace = int(SESSION_CLOSE_GRACE.total_seconds())
    else:
        end = at_ist(exchanges.ist_date(ts), hint.latest_close)
        grace = int(SESSION_CLOSE_GRACE.total_seconds())
    return _data_as_of(db, key, ts, now) < end + grace


def _add_stats(total: CacheStats, part: CacheStats) -> None:
    total.openalgo_calls += part.openalgo_calls
    total.cache_hits = part.cache_hits  # the last pass saw every returned bar
    total.fetched_rows += part.fetched_rows
    total.no_data_ranges += part.no_data_ranges
    total.errors.extend(part.errors)


def _chunks(gap: Span, key: SeriesKey, align: ResampleRule | CalendarRule | None) -> list[Span]:
    """Split a gap into request chunks, optionally cut at period boundaries."""
    size = _chunk_seconds(key)
    if align is None:
        return ranges.chunk(gap, size)
    pieces: list[Span] = []
    cursor = gap.start
    while cursor <= gap.end:
        stop = min(cursor + size - 1, gap.end)
        if stop < gap.end:
            # Move the cut back to the start of the period holding the
            # day after ``stop``, unless that would leave an empty chunk.
            boundary = period_start(exchanges.ist_date(stop + 1), align)
            boundary_ts = exchanges.ist_day_start(boundary)
            if boundary_ts > cursor:
                stop = boundary_ts - 1
        pieces.append(Span(cursor, stop))
        cursor = stop + 1
    return pieces


def _chunk_seconds(key: SeriesKey) -> int:
    if not exchanges.is_intraday(key.interval):
        return CHUNK_DAYS_CALENDAR * DAY
    if key.interval.endswith("s"):
        return CHUNK_DAYS_SECONDS * DAY
    return CHUNK_DAYS_INTRADAY * DAY


def _stops_request(error: GatewayError) -> bool:
    """True if every later chunk would fail the same way (see _RANGE_ERRORS)."""
    if error.error_type not in _RANGE_ERRORS:
        return True
    return error.status_code in _AUTH_STATUS


def _daily_tail_stale(exchange: str, fetched_at: datetime, now: datetime) -> bool:
    """Whether a non-final D tail must be refetched.

    While the session may still be running (before today's close hint plus a
    grace period, or always for markets that never close) the D bar can
    still change, so it gets the intraday TTL. After that, a tail fetched
    after the close is trusted until the next close.
    """
    if now - fetched_at <= INTRADAY_TAIL_TTL:
        return False
    if exchange in exchanges.ALWAYS_OPEN_EXCHANGES:
        return True
    settled = exchanges.session_close_today(exchange, now) + SESSION_CLOSE_GRACE
    if now < settled:
        return True
    return fetched_at < settled


def _history_adjusted(anchors: Sequence[OhlcvBar], answer: Sequence[BarRow]) -> bool:
    """True if the broker's closes for the anchor bars moved beyond the tolerance."""
    by_ts = {row["ts"]: row for row in answer}
    for bar in anchors:
        fresh = by_ts.get(bar.ts)
        if fresh is None or bar.close == 0:
            continue
        if abs(fresh["close"] - bar.close) / abs(bar.close) > ADJUSTMENT_TOLERANCE:
            return True
    return False


def _uncovered(db: Session, key: SeriesKey, start: int, end: int) -> list[Span]:
    """Parts of [start, end] with no coverage at all for ``key``."""
    if start > end:
        return []
    covered = [(c.start_ts, c.end_ts) for c in ohlcv_repo.list_coverage(db, key)]
    return ranges.gaps(start, end, covered)


def _count_hits(bars: Sequence[OhlcvBar], fetched: Sequence[Span]) -> int:
    """Returned bars that were already cached (not inside a span fetched now)."""
    return sum(1 for bar in bars if not any(span.covers(bar.ts) for span in fetched))


def _tail_fetched_at(
    row: OhlcvCoverage, old_rows: Sequence[OhlcvCoverage], piece: Span, now: datetime
) -> datetime:
    """Oldest fetch time among old non-final spans still inside ``row`` (else now)."""
    times = []
    for old in old_rows:
        if old.is_final:
            continue
        leftover = ranges.subtract([(old.start_ts, old.end_ts)], [piece])
        if ranges.intersect(leftover, (row.start_ts, row.end_ts)):
            times.append(old.fetched_at)
    return min(times, default=now)


def _bar_row(bar: OhlcvBar) -> BarRow:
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
        days = _default_days(interval)
    today: date = exchanges.ist_today(now)
    start = today - timedelta(days=days)
    return exchanges.ist_day_start(start), exchanges.ist_day_end(today)


def _default_days(interval: str) -> int:
    if interval in ("W", "M"):
        return 5 * 365
    if interval == "D":
        return 365
    if interval in exchanges.ACCEPTED_INTERVALS and interval not in DB_ONLY_INTERVALS:
        return 10
    # Custom codes: enough history for a readable chart of that bar size.
    try:
        spec = parse_timeframe(normalise_tf_code(interval))
    except TimeframeRuleError:
        return 10
    if spec.family in ("weeks", "months"):
        return 10 * 365 if spec.family == "months" and spec.count >= 3 else 5 * 365
    if spec.family == "days":
        return 2 * 365
    return 30 if spec.seconds >= 3600 else 10


def _custom_bar_dict(row: Any) -> dict[str, Any]:
    return {
        "time": row["ts"],
        "open": row["open"],
        "high": row["high"],
        "low": row["low"],
        "close": row["close"],
        "volume": row["volume"],
        "oi": row["oi"],
        "incomplete": bool(row["incomplete"]),
        "session_truncated": bool(row["session_truncated"]),
    }
