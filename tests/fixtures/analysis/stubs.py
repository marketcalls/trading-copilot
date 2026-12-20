"""Stubbed bar and indicator sources for the analysis facades (no network, no SDK math).

``StubOhlcv`` mirrors the public ``OhlcvService.get_bars`` signature and
serves a fixed series per timeframe; ``StubIndicators`` mirrors
``IndicatorService.compute_indicator`` and returns constant ATR and ADX
values on exactly the requested bar times, so a test controls every number
the analysis sees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.ohlcv import SeriesKey
from app.services.analysis.loader import AnalysisDeps
from app.services.indicator_params import IndicatorError
from app.services.ohlcv_service import CacheStats


@dataclass
class StubResult:
    key: SeriesKey
    bars: list[dict[str, Any]]
    stats: CacheStats
    source: str = "broker"
    last_incomplete: bool = False
    partial: bool = False


@dataclass
class StubOhlcv:
    series: dict[str, list[dict[str, Any]]]
    failures: dict[str, Exception] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)
    last_incomplete: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)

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
    ) -> StubResult:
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
        if interval in self.failures:
            raise self.failures[interval]
        bars = self.series.get(interval, [])
        inside = next((i for i, b in enumerate(bars) if b["time"] >= from_ts), len(bars))
        start = max(0, inside - warmup_bars)
        rows = [dict(b) for b in bars[start:] if b["time"] <= to_ts]
        return StubResult(
            key=SeriesKey(symbol.upper(), exchange.upper(), interval),
            bars=rows,
            stats=CacheStats(errors=list(self.errors)),
            # Like the real service: only the newest bar of the series can be forming.
            last_incomplete=self.last_incomplete
            and bool(rows)
            and rows[-1]["time"] == bars[-1]["time"],
        )


@dataclass
class StubIndicators:
    ohlcv: StubOhlcv
    atr: float | None = 1.0
    adx: dict[str, float] = field(
        default_factory=lambda: {"adx": 30.0, "plus_di": 25.0, "minus_di": 12.0}
    )
    adx_by_timeframe: dict[str, dict[str, float]] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)
    # Indicators whose meta says the warm-up was not satisfied (short history).
    warmup_short: set[str] = field(default_factory=set)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def compute_indicator(
        self,
        db: Any,
        symbol: str,
        exchange: str,
        timeframe: str,
        name: str,
        params: Any = None,
        from_ts: int | None = None,
        to_ts: int | None = None,
        bars: int | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"timeframe": timeframe, "name": name, "params": dict(params or {})})
        if name in self.fail:
            raise IndicatorError(f"{name} refused by the stub")
        times = [
            b["time"]
            for b in self.ohlcv.series.get(timeframe, [])
            if (from_ts is None or b["time"] >= from_ts) and (to_ts is None or b["time"] <= to_ts)
        ]
        if name == "atr":
            outputs = {"atr": [self.atr] * len(times)}
        elif name == "adx":
            reading = self.adx_by_timeframe.get(timeframe, self.adx)
            outputs = {key: [value] * len(times) for key, value in reading.items()}
        else:
            raise IndicatorError(f"the stub does not compute {name}")
        meta = {"warmup_satisfied": name not in self.warmup_short}
        return {"time": times, "outputs": outputs, "meta": meta}


def stub_deps(
    series: dict[str, list[dict[str, Any]]], *, now: datetime | None = None, **indicator_kwargs: Any
) -> tuple[AnalysisDeps, StubOhlcv, StubIndicators]:
    """Deps over the given series; the clock defaults to just after the newest bar."""
    ohlcv = StubOhlcv(series)
    indicators = StubIndicators(ohlcv, **indicator_kwargs)
    if now is None:
        newest = max((b[-1]["time"] for b in series.values() if b), default=0)
        now = datetime.fromtimestamp(newest + 60, tz=UTC)
    moment = now
    return AnalysisDeps(ohlcv=ohlcv, indicators=indicators, clock=lambda: moment), ohlcv, indicators
