"""Loads the bars, ATR and ADX one analysis needs, through the existing services.

Bars come from ``OhlcvService.get_bars`` (cache first, any timeframe code
including custom ones) and ATR and ADX from ``IndicatorService`` (the SDK's
``openalgo.ta``, with its own warm-up). Nothing here computes an indicator
by hand: if the indicator service cannot deliver ATR, the analysis falls
back to the percent modes of the tools and says so in ``warnings`` instead
of guessing a volatility number.

The analysis window is either an explicit [from_ts, to_ts] (the chart's
visible range) or the newest N bars up to ``to_ts`` (default now), N from
the prefs. Both are passed to get_bars exactly as the indicator service
does, so the two agree on which bars a window holds.

The newest bar may still be forming (market hours on intraday or D, and
any time for W and M). Its high, low and close are provisional, so the
structural tools (pivot confirmation, zigzag reversal, zone extension and
breakout) run on ``Series.confirmed_bars`` only: otherwise a swing could
be reported as confirmed and vanish twenty minutes later (repainting).
The forming bar is kept in ``bars`` for the last close and the trend
break check, whose evidence is then marked provisional.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from app.services.analysis.models import is_intraday_bars
from app.services.analysis.prefs import AnalysisPrefs

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


class AnalysisDataError(Exception):
    """No bars could be loaded for an analysis. ``error_type`` is machine-readable."""

    def __init__(self, message: str, error_type: str = "no_data") -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error_type": self.error_type, "message": self.message}


class BarSource(Protocol):
    """The part of OhlcvService the analysis uses."""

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
    ) -> Any: ...


class IndicatorSource(Protocol):
    """The part of IndicatorService the analysis uses."""

    async def compute_indicator(
        self,
        db: Any,
        symbol: str,
        exchange: str,
        timeframe: str,
        name: str,
        params: Mapping[str, Any] | None = None,
        from_ts: int | None = None,
        to_ts: int | None = None,
        bars: int | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class AnalysisDeps:
    """Services an analysis call needs. Built per request; holds no state."""

    ohlcv: BarSource
    indicators: IndicatorSource
    clock: Clock = field(default=lambda: datetime.now(UTC))

    @classmethod
    def from_state(cls, state: Any) -> AnalysisDeps:
        """Deps from ``app.state`` (the shared OHLCV service and indicator catalogue)."""
        # Imported here: the indicator service pulls in the SDK catalogue,
        # which the pure analysis modules and their tests do not need.
        from app.services.indicator_service import IndicatorService

        clock = getattr(state, "copilot_clock", None) or (lambda: datetime.now(UTC))
        indicators = IndicatorService(
            state.ohlcv_service, getattr(state, "indicator_catalog", None), clock=clock
        )
        return cls(ohlcv=state.ohlcv_service, indicators=indicators, clock=clock)


@dataclass(slots=True)
class Series:
    """Bars of one window with ATR aligned to them and the latest ADX reading."""

    symbol: str
    exchange: str
    timeframe: str
    bars: list[dict[str, Any]]
    atr: list[float | None]
    adx: dict[str, float | None]
    intraday: bool
    last_incomplete: bool = False
    partial: bool = False
    source: str | None = None
    warnings: list[dict[str, str]] = field(default_factory=list)

    @property
    def has_atr(self) -> bool:
        return any(v is not None for v in self.atr)

    @property
    def last_atr(self) -> float | None:
        return next((v for v in reversed(self.atr) if v is not None), None)

    @property
    def forming(self) -> bool:
        """True when the newest bar is still forming and other bars exist."""
        return self.last_incomplete and len(self.bars) > 1

    @property
    def confirmed_bars(self) -> list[dict[str, Any]]:
        """The final bars only: what swings and zones may be built from."""
        return self.bars[:-1] if self.forming else self.bars

    @property
    def confirmed_atr(self) -> list[float | None] | None:
        """ATR aligned with ``confirmed_bars``, or None without any ATR."""
        if not self.has_atr:
            return None
        return self.atr[:-1] if self.forming else self.atr


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_bar(bar: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        row = {
            "time": int(bar["time"]),
            "open": float(bar["open"]),
            "high": float(bar["high"]),
            "low": float(bar["low"]),
            "close": float(bar["close"]),
            "volume": _finite(bar.get("volume")) or 0.0,
        }
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(row[k]) for k in ("open", "high", "low", "close")):
        return None
    return row


def _align(times: Sequence[int], indicator: Mapping[str, Any], output: str) -> list[float | None]:
    by_time = dict(
        zip(
            (int(t) for t in indicator.get("time") or []),
            indicator.get("outputs", {}).get(output) or [],
            strict=False,
        )
    )
    return [_finite(by_time.get(t)) for t in times]


async def load_series(
    db: Any,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    prefs: AnalysisPrefs,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    want_adx: bool = True,
    request_id: str | None = None,
) -> Series:
    """Bars plus ATR and ADX for one window. Raises AnalysisDataError or BarsRequestError."""
    end = int(to_ts) if to_ts is not None else int(deps.clock().timestamp())
    if from_ts is not None:
        result = await deps.ohlcv.get_bars(
            db, symbol, exchange, timeframe, int(from_ts), end, request_id=request_id
        )
        rows = [b for b in result.bars if int(b["time"]) <= end]
        if bars is not None:
            rows = rows[-bars:]
    else:
        count = bars or prefs.analysis_bars
        # The newest ``count`` bars up to ``end``: all of them "warm-up"
        # before end, which reuses get_bars' session-aware look-back.
        result = await deps.ohlcv.get_bars(
            db, symbol, exchange, timeframe, end, end, request_id=request_id, warmup_bars=count
        )
        rows = [b for b in result.bars if int(b["time"]) <= end][-count:]

    cleaned = [row for row in (_clean_bar(b) for b in rows) if row is not None]
    key = getattr(result, "key", None)
    if not cleaned:
        errors = list(getattr(getattr(result, "stats", None), "errors", []) or [])
        if errors:
            first = errors[0]
            raise AnalysisDataError(
                str(first.get("message", "no data")), str(first.get("error_type", "no_data"))
            )
        raise AnalysisDataError(f"No {timeframe} bars for {symbol} in that window")

    series = Series(
        symbol=str(getattr(key, "symbol", symbol)),
        exchange=str(getattr(key, "exchange", exchange)),
        timeframe=str(getattr(key, "interval", timeframe)),
        bars=cleaned,
        atr=[None] * len(cleaned),
        adx={"adx": None, "plus_di": None, "minus_di": None},
        intraday=is_intraday_bars(cleaned),
        # Only the newest bar of the series can be forming; a window that
        # ends earlier holds final bars only.
        last_incomplete=bool(getattr(result, "last_incomplete", False))
        and rows[-1] is result.bars[-1],
        partial=bool(getattr(result, "partial", False)),
        source=getattr(result, "source", None),
    )
    window = (cleaned[0]["time"], cleaned[-1]["time"])
    times = [b["time"] for b in cleaned]

    atr = await _indicator(
        db, deps, series, "atr", {"period": prefs.atr_period}, window, request_id
    )
    if atr is not None:
        series.atr = _align(times, atr, "atr")
    if not series.has_atr:
        series.warnings.append(
            {
                "code": "atr_unavailable",
                "text": "ATR could not be computed; tolerances use the percent settings.",
            }
        )
    if want_adx:
        adx = await _indicator(
            db, deps, series, "adx", {"period": prefs.adx_period}, window, request_id
        )
        if adx is not None:
            for output in ("adx", "plus_di", "minus_di"):
                values = _align(times, adx, output)
                series.adx[output] = next((v for v in reversed(values) if v is not None), None)
    return series


async def _indicator(
    db: Any,
    deps: AnalysisDeps,
    series: Series,
    name: str,
    params: Mapping[str, Any],
    window: tuple[int, int],
    request_id: str | None,
) -> dict[str, Any] | None:
    """One SDK indicator over the window, or None (with a warning) if it fails."""
    # Imported lazily for the same reason as in AnalysisDeps.from_state.
    from app.services.indicator_params import IndicatorError
    from app.services.ohlcv_service import BarsRequestError

    try:
        result = await deps.indicators.compute_indicator(
            db,
            series.symbol,
            series.exchange,
            series.timeframe,
            name,
            dict(params),
            from_ts=window[0],
            to_ts=window[1],
            request_id=request_id,
        )
    except (IndicatorError, BarsRequestError) as exc:
        logger.info("Analysis could not compute %s: %s", name, exc)
        series.warnings.append(
            {"code": f"{name}_unavailable", "text": f"{name.upper()} could not be computed: {exc}"}
        )
        return None
    meta = result.get("meta") if isinstance(result, Mapping) else None
    if isinstance(meta, Mapping) and meta.get("warmup_satisfied") is False:
        # Short history (a new listing, M or a custom timeframe): the first
        # values are unsettled and the bars before them fall back to the
        # percent settings. Say so rather than let it pass silently.
        series.warnings.append(
            {
                "code": f"{name}_warmup_short",
                "text": (
                    f"Not enough history to warm up {name.upper()}: its first values are "
                    "unsettled, and bars before it use the percent settings."
                ),
            }
        )
    return result


def effective_prefs(prefs: AnalysisPrefs, series: Series) -> AnalysisPrefs:
    """``prefs`` for this series: the timeframe's own minimum touches, and ATR
    modes switched to percent when the series has no ATR."""
    update: dict[str, Any] = {}
    touches = prefs.min_touches_for(series.timeframe)
    if touches != prefs.balance_min_touches:
        update["balance_min_touches"] = touches
    if not series.has_atr:
        update.update({"zigzag_mode": "percent", "balance_mode": "percent"})
    return prefs.model_copy(update=update) if update else prefs
