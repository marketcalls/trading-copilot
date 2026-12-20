"""Indicator discovery and computation for the UI, the API and the agent.

- :func:`list_indicators` and :func:`describe_indicator` read the catalogue
  (app/services/indicator_catalog.py) so a caller knows every indicator, its
  parameters and outputs.
- :meth:`IndicatorService.compute_indicator` and
  :meth:`IndicatorService.compute_indicators_batch` fetch bars through
  ``OhlcvService.get_bars`` for any timeframe code (broker, resampled W/M or
  custom), pad the request by the indicator's warm-up, run ``openalgo.ta`` in
  a worker thread, name the outputs, trim the warm-up and return plain JSON
  data (NaN becomes None). Anchored indicators (vwap, pivot_points with an
  anchor) get a warm-up sized from the timeframe and the anchor, and values
  built from a period cut off by the start of the loaded bars are blanked
  (app/services/indicator_anchor.py).

Nothing here hard-codes an indicator choice or its parameters: every value
comes from the caller (saved preferences and skills in later phases).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.core.markets import interval_unit, normalise_tf_code
from app.db.repositories import timeframes as timeframes_repo
from app.services import indicator_anchor, indicator_compute
from app.services.indicator_catalog import IndicatorCatalog, get_catalog
from app.services.indicator_compute import IndicatorComputeError
from app.services.indicator_params import (
    IndicatorError,
    IndicatorParamError,
    ResolvedSpec,
    validate_params,
)
from app.services.indicator_spec import EXCHANGE2_PARAM, SYMBOL2_PARAM

logger = logging.getLogger(__name__)

DEFAULT_BARS: Final = 300
MAX_BARS: Final = 5000
MAX_BATCH: Final = 20
# OhlcvService refuses more warm-up than this; asking for more would turn a
# long-period request into a 400 instead of a shorter, flagged warm-up.
MAX_WARMUP_BARS: Final = 5000

Clock = Callable[[], datetime]

# Session minutes per exchange, a hint for sizing the fallback look-back only
# (docs/phase0-research.md b2, Sessions). Bars actually returned decide.
_SESSION_MINUTES: Final[dict[str, int]] = {
    "NSE": 375,
    "BSE": 375,
    "NSE_INDEX": 375,
    "BSE_INDEX": 375,
    "NFO": 390,
    "BFO": 390,
    "CDS": 480,
    "BCD": 480,
    "MCX": 895,
    "MCX_INDEX": 895,
    "NCDEX": 895,
    "CRYPTO": 1440,
}
_CODE: Final = re.compile(r"^(\d*)([smhHDWMQY])$")
_UNIT_BY_LETTER: Final[dict[str, str]] = {
    "s": "second",
    "m": "minute",
    "h": "hour",
    "H": "hour",
    "D": "day",
    "W": "week",
    "M": "month",
    "Q": "quarter",
    "Y": "year",
}


class IndicatorDataError(IndicatorError):
    """No bars could be fetched; ``error_type`` is the gateway's."""

    def __init__(self, message: str, error_type: str) -> None:
        super().__init__(message)
        self.error_type = error_type


# Discovery.


def list_indicators(
    category: str | None = None,
    search: str | None = None,
    *,
    catalog: IndicatorCatalog | None = None,
) -> list[dict[str, Any]]:
    """Summaries of every indicator, optionally filtered."""
    catalog = catalog or get_catalog()
    if category:
        keys = [key for key, _label in catalog.categories]
        if category not in keys:
            raise IndicatorParamError(f"unknown category {category!r}; one of {', '.join(keys)}")
    return [spec.summary() for spec in catalog.search(category or None, search)]


def describe_indicator(name: str, *, catalog: IndicatorCatalog | None = None) -> dict[str, Any]:
    """Full description: parameters with types, defaults and bounds, outputs, warm-up."""
    catalog = catalog or get_catalog()
    return catalog.get(name).to_dict()


def list_categories(*, catalog: IndicatorCatalog | None = None) -> list[dict[str, Any]]:
    catalog = catalog or get_catalog()
    counts: dict[str, int] = {}
    for spec in catalog.specs.values():
        counts[spec.category] = counts.get(spec.category, 0) + 1
    return [
        {"key": key, "label": label, "count": counts.get(key, 0)}
        for key, label in catalog.categories
    ]


# Computation.


@dataclass(slots=True)
class _Loaded:
    frame: pd.DataFrame
    window_start: int  # index of the first returned bar; earlier bars are warm-up
    result: Any  # BarsResult of the primary series
    calls: int
    hits: int


@dataclass(slots=True)
class _Request:
    index: int
    ident: str | None
    resolved: ResolvedSpec
    second_key: tuple[str, str] | None


class IndicatorService:
    """Computes indicators on cached bars. Cheap to construct per request."""

    def __init__(
        self,
        ohlcv: Any,
        catalog: IndicatorCatalog | None = None,
        *,
        clock: Clock | None = None,
        default_bars: int = DEFAULT_BARS,
    ) -> None:
        self._ohlcv = ohlcv
        self._catalog = catalog
        self._clock = clock or (lambda: datetime.now(UTC))
        self._default_bars = default_bars
        try:
            parameters = inspect.signature(ohlcv.get_bars).parameters
        except (TypeError, ValueError):
            parameters = {}  # type: ignore[assignment]
        # get_bars pads by warm-up itself when it can (it knows sessions and
        # period boundaries); otherwise the look-back is estimated here.
        self._native_warmup = "warmup_bars" in parameters

    @property
    def catalog(self) -> IndicatorCatalog:
        return self._catalog or get_catalog()

    @property
    def ohlcv(self) -> Any:
        """The bar source the indicators are computed on (read access for callers)."""
        return self._ohlcv

    async def compute_indicator(
        self,
        db: Session,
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
    ) -> dict[str, Any]:
        """One indicator: {time[], outputs{name: values[]}, meta{...}}.

        ``from_ts``/``to_ts`` (epoch seconds) bound the returned window;
        ``bars`` keeps only the newest that many. With neither, the newest
        ``default_bars`` bars up to now are returned. Raises IndicatorError
        subclasses (bad name or params, SDK refusal, no data) and
        BarsRequestError (bad symbol, exchange or timeframe).
        """
        batch = await self._compute(
            db,
            symbol,
            exchange,
            timeframe,
            [{"name": name, "params": dict(params or {})}],
            from_ts,
            to_ts,
            bars,
            request_id=request_id,
            capture_errors=False,
        )
        item = batch["results"][0]
        meta = {**batch["meta"], "warmup": item["warmup"], "warmup_satisfied": item["warmup_ok"]}
        return {
            "symbol": batch["symbol"],
            "exchange": batch["exchange"],
            "timeframe": batch["timeframe"],
            "indicator": item["name"],
            "params": item["params"],
            "time": batch["time"],
            "outputs": item["outputs"],
            "output_info": item["output_info"],
            "meta": meta,
        }

    async def compute_indicators_batch(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        specs: Sequence[Mapping[str, Any]],
        from_ts: int | None = None,
        to_ts: int | None = None,
        bars: int | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Several indicators on the same bars: one fetch, padded by the largest warm-up.

        ``specs`` items are {"name", "params", "id" (optional)}. Invalid specs
        fail the whole call; an SDK refusal is reported on that item only.
        """
        return await self._compute(
            db,
            symbol,
            exchange,
            timeframe,
            specs,
            from_ts,
            to_ts,
            bars,
            request_id=request_id,
            capture_errors=True,
        )

    async def _compute(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        specs: Sequence[Mapping[str, Any]],
        from_ts: int | None,
        to_ts: int | None,
        bars: int | None,
        *,
        request_id: str | None,
        capture_errors: bool,
    ) -> dict[str, Any]:
        requests = self._resolve_all(specs)
        from_ts, to_ts, bars = _check_window(from_ts, to_ts, bars)
        shape = bar_shape(db, timeframe, exchange)
        needed = [indicator_anchor.anchored_warmup(r.resolved, shape) for r in requests]
        warmup = min(MAX_WARMUP_BARS, max(needed))
        loaded = await self._load(
            db, symbol, exchange, timeframe, warmup, from_ts, to_ts, bars, request_id
        )
        result = loaded.result
        seconds = await self._second_series(
            db, requests, loaded, exchange, timeframe, to_ts, request_id
        )
        computed = await asyncio.to_thread(
            _compute_all, requests, loaded.frame, seconds, capture_errors
        )

        start = loaded.window_start
        times = indicator_compute.frame_times(loaded.frame)[start:]
        items: list[dict[str, Any]] = []
        for request, outcome, wanted in zip(requests, computed, needed, strict=True):
            resolved = request.resolved
            item: dict[str, Any] = {
                "id": request.ident,
                "name": resolved.spec.name,
                "params": resolved.public_params(),
                "warmup": wanted,
                "warmup_ok": start >= wanted,
                "output_info": [o.to_dict() for o in resolved.outputs],
            }
            if isinstance(outcome, IndicatorError):
                item["outputs"] = {}
                item["error"] = {"error_type": outcome.error_type, "message": str(outcome)}
            else:
                first = indicator_anchor.first_valid_bar(resolved, loaded.frame.index)
                if first is not None:
                    # Exact for anchored values: the first bar built from
                    # complete periods only, as the SDK splits them.
                    outcome = indicator_anchor.blank_before(outcome, first)
                    item["warmup_ok"] = start >= first
                item["outputs"] = {
                    name: indicator_compute.to_json_values(values[start:])
                    for name, values in outcome.items()
                }
            items.append(item)

        key = getattr(result, "key", None)
        return {
            "symbol": getattr(key, "symbol", symbol),
            "exchange": getattr(key, "exchange", exchange),
            "timeframe": getattr(key, "interval", timeframe),
            "time": times,
            "results": items,
            "meta": {
                "warmup": warmup,
                "warmup_available": start,
                "bars_used": len(loaded.frame),
                "bars": len(times),
                "timeframe": getattr(key, "interval", timeframe),
                "source": getattr(result, "source", None),
                "base": self._base(db, result, timeframe),
                "incomplete_last_bar": _incomplete_last(result, loaded.frame),
                "partial": bool(getattr(result, "partial", False)),
                "openalgo_calls": loaded.calls,
                "cache_hits": loaded.hits,
            },
        }

    def _resolve_all(self, specs: Sequence[Mapping[str, Any]]) -> list[_Request]:
        if not specs:
            raise IndicatorParamError("no indicators requested")
        if len(specs) > MAX_BATCH:
            raise IndicatorParamError(f"at most {MAX_BATCH} indicators per batch")
        catalog = self.catalog
        requests: list[_Request] = []
        for index, item in enumerate(specs):
            prefix = f"indicator {index + 1}" if len(specs) > 1 else ""
            try:
                if not isinstance(item, Mapping):
                    raise IndicatorParamError("each indicator must be an object")
                params = item.get("params") or {}
                if not isinstance(params, Mapping):
                    raise IndicatorParamError("params must be an object")
                spec = catalog.get(str(item.get("name", "")))
                resolved = validate_params(spec, params, catalog.get)
            except IndicatorError as exc:
                if prefix:
                    raise type(exc)(f"{prefix}: {exc}") from exc
                raise
            except (ValueError, ArithmeticError) as exc:
                # Safety net: any other parsing failure in caller-supplied
                # parameters (an int digit limit, an overflow) is still a bad
                # parameter, never a server error.
                where = f"{prefix}: " if prefix else ""
                raise IndicatorParamError(f"{where}invalid parameters: {exc}") from exc
            second_key = None
            if spec.needs_second_series:
                second_key = (
                    str(resolved.values[SYMBOL2_PARAM]),
                    str(resolved.values.get(EXCHANGE2_PARAM) or ""),
                )
            ident = item.get("id")
            requests.append(
                _Request(index, str(ident) if ident is not None else None, resolved, second_key)
            )
        return requests

    async def _load(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        warmup: int,
        from_ts: int | None,
        to_ts: int | None,
        bars: int | None,
        request_id: str | None,
    ) -> _Loaded:
        end = to_ts if to_ts is not None else int(self._clock().timestamp())
        if from_ts is None:
            count = bars or self._default_bars
            # Everything is warm-up relative to "end": the newest ``count``
            # bars become the window afterwards. That reuses get_bars'
            # session-aware look-back for "the last N bars" too.
            wanted = min(MAX_WARMUP_BARS, count + warmup)
            result = await self._fetch(
                db, symbol, exchange, timeframe, end, end, wanted, request_id
            )
            frame = indicator_compute.build_frame([b for b in result.bars if b["time"] <= end])
            start = max(0, len(frame) - count)
        else:
            result = await self._fetch(
                db, symbol, exchange, timeframe, from_ts, end, warmup, request_id
            )
            frame = indicator_compute.build_frame([b for b in result.bars if b["time"] <= end])
            # get_bars widens a calendar window to its period start (a W bar
            # is stamped on Monday); that bar belongs to the window too.
            window_from = from_ts
            if self._native_warmup:
                window_from = min(from_ts, int(getattr(result, "from_ts", from_ts)))
            times = np.asarray(indicator_compute.frame_times(frame), dtype="int64")
            start = int(np.searchsorted(times, window_from, side="left"))
            if bars is not None:
                start = max(start, len(frame) - bars)
        stats = getattr(result, "stats", None)
        errors = list(getattr(stats, "errors", []) or [])
        if frame.empty and errors:
            first = errors[0]
            raise IndicatorDataError(
                str(first.get("message", "no data")), str(first.get("error_type", "no_data"))
            )
        return _Loaded(
            frame=frame,
            window_start=start,
            result=result,
            calls=int(getattr(stats, "openalgo_calls", 0)),
            hits=int(getattr(stats, "cache_hits", 0)),
        )

    async def _fetch(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        from_ts: int,
        to_ts: int,
        warmup: int,
        request_id: str | None,
    ) -> Any:
        if self._native_warmup:
            return await self._ohlcv.get_bars(
                db,
                symbol,
                exchange,
                timeframe,
                from_ts,
                to_ts,
                request_id=request_id,
                warmup_bars=warmup,
            )
        lookback = approx_lookback_seconds(db, timeframe, exchange, warmup)
        return await self._ohlcv.get_bars(
            db,
            symbol,
            exchange,
            timeframe,
            max(0, from_ts - lookback),
            to_ts,
            request_id=request_id,
        )

    async def _second_series(
        self,
        db: Session,
        requests: Sequence[_Request],
        loaded: _Loaded,
        exchange: str,
        timeframe: str,
        to_ts: int | None,
        request_id: str | None,
    ) -> dict[tuple[str, str], pd.Series]:
        """Close of each distinct second symbol, over the primary's bar range."""
        keys = {r.second_key for r in requests if r.second_key is not None}
        if not keys or loaded.frame.empty:
            return {}
        times = indicator_compute.frame_times(loaded.frame)
        end = to_ts if to_ts is not None else times[-1]
        out: dict[tuple[str, str], pd.Series] = {}
        for key in sorted(keys):
            symbol2, exchange2 = key
            result = await self._fetch(
                db, symbol2, exchange2 or exchange, timeframe, times[0], end, 0, request_id
            )
            frame2 = indicator_compute.build_frame(result.bars)
            loaded.calls += int(getattr(getattr(result, "stats", None), "openalgo_calls", 0))
            out[key] = frame2["close"]
        return out

    def _base(self, db: Session, result: Any, timeframe: str) -> str | None:
        base = getattr(result, "base_interval", None)
        if base:
            return str(base)
        code = getattr(getattr(result, "key", None), "interval", None) or normalise_tf_code(
            timeframe
        )
        row = timeframes_repo.get_by_code(db, code)
        if row is not None and row.base_code:
            return row.base_code
        if code in exchanges.RESAMPLABLE_FROM_D:
            return "D"
        return code


def _compute_all(
    requests: Sequence[_Request],
    frame: pd.DataFrame,
    seconds: Mapping[tuple[str, str], pd.Series],
    capture_errors: bool,
) -> list[dict[str, np.ndarray] | IndicatorError]:
    """Worker-thread body: run every request on the shared frame."""
    out: list[dict[str, np.ndarray] | IndicatorError] = []
    for request in requests:
        second = seconds.get(request.second_key) if request.second_key else None
        try:
            if frame.empty:
                raise IndicatorComputeError(f"{request.resolved.spec.name}: no bars in range")
            out.append(indicator_compute.run(request.resolved, frame, second=second))
        except IndicatorError as exc:
            if not capture_errors:
                raise
            out.append(exc)
    return out


def _check_window(
    from_ts: int | None, to_ts: int | None, bars: int | None
) -> tuple[int | None, int | None, int | None]:
    def as_int(name: str, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise IndicatorParamError(f"{name} must be a whole number")
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise IndicatorParamError(f"{name} must be a whole number") from exc
        if isinstance(value, float) and not value.is_integer():
            raise IndicatorParamError(f"{name} must be a whole number")
        return number

    start, end, count = as_int("from", from_ts), as_int("to", to_ts), as_int("bars", bars)
    if start is not None and start < 0:
        raise IndicatorParamError("from must not be negative")
    if end is not None and end < 0:
        raise IndicatorParamError("to must not be negative")
    if start is not None and end is not None and start > end:
        raise IndicatorParamError("from must not be after to")
    if count is not None and not 1 <= count <= MAX_BARS:
        raise IndicatorParamError(f"bars must be between 1 and {MAX_BARS}")
    return start, end, count


def _incomplete_last(result: Any, frame: pd.DataFrame) -> bool:
    """True when the newest returned bar is still forming."""
    bars = getattr(result, "bars", None) or []
    if frame.empty or not bars:
        return False
    last = bars[-1]
    if int(last["time"]) != indicator_compute.frame_times(frame)[-1]:
        return False  # the window ends before the forming bar
    return bool(getattr(result, "last_incomplete", False) or last.get("incomplete", False))


def bar_shape(db: Session, timeframe: str, exchange: str) -> indicator_anchor.BarShape:
    """What one bar of ``timeframe`` spans on ``exchange`` (for anchored warm-ups)."""
    unit, multiplier = timeframe_unit(db, timeframe)
    market = (exchange or "").strip().upper()
    return indicator_anchor.BarShape(
        unit=unit,
        multiplier=multiplier,
        session_minutes=_SESSION_MINUTES.get(market, 375),
        always_open=market in exchanges.ALWAYS_OPEN_EXCHANGES,
    )


def timeframe_unit(db: Session, timeframe: str) -> tuple[str, int]:
    """(unit, multiplier) of any timeframe code: table row, broker code or pattern."""
    code = normalise_tf_code(timeframe)
    row = timeframes_repo.get_by_code(db, code)
    if row is not None:
        return row.unit, row.multiplier
    try:
        return interval_unit(code)
    except ValueError:
        pass
    match = _CODE.match(timeframe.strip())
    if match is None:
        return "day", 1
    return _UNIT_BY_LETTER[match.group(2)], int(match.group(1) or 1)


def approx_lookback_seconds(db: Session, timeframe: str, exchange: str, bars: int) -> int:
    """Calendar seconds that should hold ``bars`` bars (generous on purpose).

    Used only when get_bars cannot pad by warm-up itself. Over-fetching costs
    a few cached rows; under-fetching would return unstable leading values.
    """
    if bars <= 0:
        return 0
    unit, multiplier = timeframe_unit(db, timeframe)
    always_open = exchange.upper() == "CRYPTO"
    week = 1.0 if always_open else 7 / 5
    minutes = {"second": 1 / 60, "minute": 1, "hour": 60}.get(unit)
    if minutes is not None:
        session = _SESSION_MINUTES.get(exchange.upper(), 375)
        per_session = max(1.0, session / (minutes * multiplier))
        days = bars / per_session * week * 1.3 + 7
    else:
        per_bar = {"day": 1.0, "week": 7.0, "month": 31.0, "quarter": 92.0, "year": 366.0}
        span = per_bar.get(unit, 1.0) * multiplier
        days = bars * span * (week if unit == "day" else 1.0) * 1.3 + 14
    return math.ceil(days * 86400)
