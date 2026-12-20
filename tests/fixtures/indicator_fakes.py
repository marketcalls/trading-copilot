"""Stand-ins for OhlcvService.get_bars used by the indicator tests (no network).

``FakeOhlcv`` mirrors the public get_bars signature, including the
``warmup_bars`` keyword: it returns the bars in [from_ts, to_ts] plus up to
``warmup_bars`` earlier ones, like the real service. ``LegacyFakeOhlcv`` has
the Phase 1 signature (no warmup_bars) to exercise the look-back fallback.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.adapters.openalgo import exchanges
from app.db.repositories.ohlcv import SeriesKey
from app.services.ohlcv_service import CacheStats


def daily_bars(
    count: int, *, start: date = date(2023, 1, 2), seed: float = 0.0
) -> list[dict[str, Any]]:
    """Weekday bars stamped at IST midnight with a smooth deterministic price path."""
    bars: list[dict[str, Any]] = []
    day = start
    index = 0
    while len(bars) < count:
        if day.weekday() < 5:
            base = 1000.0 + 50.0 * math.sin((index + seed) / 7.0) + index * 0.5
            close = base + 3.0 * math.cos((index + seed) / 3.0)
            bars.append(
                {
                    "time": exchanges.ist_day_start(day),
                    "open": round(base, 4),
                    "high": round(max(base, close) + 4.0 + (index % 3), 4),
                    "low": round(min(base, close) - 4.0 - (index % 2), 4),
                    "close": round(close, 4),
                    "volume": 100_000 + (index * 137) % 5000,
                    "oi": 0,
                }
            )
            index += 1
        day += timedelta(days=1)
    return bars


def after_last(bars: list[dict[str, Any]]) -> datetime:
    """A clock value one day after the newest bar."""
    return datetime.fromtimestamp(bars[-1]["time"], tz=UTC) + timedelta(days=1)


@dataclass
class FakeResult:
    key: SeriesKey
    source: str
    from_ts: int
    to_ts: int
    bars: list[dict[str, Any]]
    stats: CacheStats
    last_incomplete: bool = False
    partial: bool = False
    base_interval: str | None = None
    warmup: int = 0


@dataclass
class FakeOhlcv:
    bars: list[dict[str, Any]]
    by_symbol: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    last_incomplete: bool = False
    source: str = "broker"
    base_interval: str | None = None
    errors: list[dict[str, str]] = field(default_factory=list)
    # Return bars past to_ts, as get_bars does when it widens to whole days.
    ignore_to: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)

    def _series(self, symbol: str) -> list[dict[str, Any]]:
        return self.by_symbol.get(symbol.upper(), self.bars)

    def _result(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        from_ts: int,
        to_ts: int,
        rows: list[dict[str, Any]],
        warmup: int,
    ) -> FakeResult:
        stats = CacheStats(openalgo_calls=1, errors=list(self.errors))
        series = self._series(symbol)
        # Like the real service: only the newest bar of the series can be forming.
        forming = self.last_incomplete and bool(rows) and rows[-1] == series[-1]
        return FakeResult(
            key=SeriesKey(symbol.upper(), exchange.upper(), interval),
            source=self.source,
            from_ts=from_ts,
            to_ts=to_ts,
            bars=[dict(row) for row in rows],
            stats=stats,
            last_incomplete=forming,
            base_interval=self.base_interval,
            warmup=warmup,
        )

    async def get_bars(
        self,
        db: Any,
        symbol: str,
        exchange: str,
        interval: str,
        from_ts: int,
        to_ts: int,
        *,
        request_id: str | None = None,
        warmup_bars: int = 0,
    ) -> FakeResult:
        self.calls.append(
            {
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval,
                "from_ts": from_ts,
                "to_ts": to_ts,
                "warmup_bars": warmup_bars,
            }
        )
        series = self._series(symbol)
        inside = next((i for i, bar in enumerate(series) if bar["time"] >= from_ts), len(series))
        start = max(0, inside - warmup_bars)
        rows = [bar for bar in series[start:] if self.ignore_to or bar["time"] <= to_ts]
        return self._result(symbol, exchange, interval, from_ts, to_ts, rows, inside - start)


@dataclass
class LegacyFakeOhlcv(FakeOhlcv):
    """The Phase 1 get_bars signature: no warm-up support."""

    async def get_bars(  # type: ignore[override]
        self,
        db: Any,
        symbol: str,
        exchange: str,
        interval: str,
        from_ts: int,
        to_ts: int,
        *,
        request_id: str | None = None,
    ) -> FakeResult:
        self.calls.append(
            {"symbol": symbol, "interval": interval, "from_ts": from_ts, "to_ts": to_ts}
        )
        rows = [bar for bar in self._series(symbol) if from_ts <= bar["time"] <= to_ts]
        return self._result(symbol, exchange, interval, from_ts, to_ts, rows, 0)
