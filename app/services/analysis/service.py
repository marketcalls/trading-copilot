"""Async facades over the analysis tools: load data, run the tool, return JSON.

These are what the agent's tools call. Each one:

1. loads the saved ``analysis_prefs`` and applies the caller's ``overrides``
   (validated through the same bounds, so a tool call cannot pass a pivot
   strength of 0 or a stack of 20 timeframes);
2. loads bars through ``OhlcvService.get_bars`` and ATR and ADX through
   ``IndicatorService`` (see loader.py);
3. runs the deterministic tool and returns a JSON-safe dict: times as UTC
   epoch seconds with IST labels, prices rounded, no NaN.

Every result carries ``params`` (the exact settings used) and ``window`` so
a fact in an answer can be traced to the numbers that produced it.
Errors: AnalysisDataError (no bars), BarsRequestError (bad symbol, exchange
or timeframe) and pydantic ValidationError (bad overrides) propagate; the
agent runtime turns them into a failed tool result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy.orm import Session

from app.services.analysis import prefs as prefs_module
from app.services.analysis.confirmed import confirmed_swings, confirmed_zones, trend_of
from app.services.analysis.loader import (
    AnalysisDataError,
    AnalysisDeps,
    Series,
    effective_prefs,
    load_series,
)
from app.services.analysis.models import clean_number, ist_label
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.summary import summarize_bars
from app.services.analysis.topdown import top_down_summary

__all__ = [
    "AnalysisDataError",
    "AnalysisDeps",
    "analyze_balance",
    "analyze_structure",
    "analyze_swings",
    "analyze_top_down",
    "analyze_trend",
    "resolve_prefs",
    "summarize_window",
]

SWING_PARAMS: Final = (
    "swing_method",
    "pivot_left",
    "pivot_right",
    "pivot_alternate",
    "zigzag_mode",
    "zigzag_pct",
    "zigzag_atr_mult",
    "equal_tolerance_atr",
    "equal_tolerance_pct",
    "atr_period",
)
TREND_PARAMS: Final = (
    *SWING_PARAMS,
    "adx_period",
    "adx_trend_threshold",
    "adx_strong_threshold",
    "trend_break_check",
)
BALANCE_PARAMS: Final = (
    "balance_mode",
    "balance_max_height_atr",
    "balance_max_range_pct",
    "balance_min_bars",
    "balance_min_touches",
    "balance_touch_tolerance_atr",
    "balance_touch_tolerance_pct",
    "balance_touch_reset_atr",
    "balance_touch_reset_pct",
    "balance_merge",
    "balance_merge_gap_bars",
    "balance_merge_max_height_factor",
    "balance_break_buffer_atr",
    "balance_max_zones",
    "balance_edge_source",
    "balance_touch_source",
    "balance_min_touches_by_tf",
    "balance_min_height_tol",
    "atr_period",
)
TOPDOWN_PARAMS: Final = (*TREND_PARAMS, *BALANCE_PARAMS, "topdown_bars")


def resolve_prefs(db: Session, overrides: Mapping[str, Any] | None = None) -> AnalysisPrefs:
    """Saved prefs with per-call overrides applied (validated, never saved)."""
    saved = prefs_module.get_analysis_prefs(db)
    if not overrides:
        return saved
    unknown = sorted(set(overrides) - set(AnalysisPrefs.model_fields))
    if unknown:
        raise ValueError(f"unknown analysis parameter: {', '.join(unknown)}")
    merged = {**saved.model_dump(), **dict(overrides)}
    if "balance_min_touches" in overrides and "balance_min_touches_by_tf" not in overrides:
        # A touch count asked for in this call holds on every timeframe of
        # the call; the saved per-timeframe counts would otherwise replace it
        # (effective_prefs) without the caller knowing.
        merged["balance_min_touches_by_tf"] = {}
    return AnalysisPrefs.model_validate(merged)


def _params(prefs: AnalysisPrefs, names: Sequence[str]) -> dict[str, Any]:
    dumped = prefs.model_dump(mode="json")
    return {name: dumped[name] for name in dict.fromkeys(names)}


def _header(series: Series, prefs: AnalysisPrefs, names: Sequence[str]) -> dict[str, Any]:
    first, last = series.bars[0]["time"], series.bars[-1]["time"]
    return {
        "symbol": series.symbol,
        "exchange": series.exchange,
        "timeframe": series.timeframe,
        "window": {
            "from": first,
            "from_ist": ist_label(first, intraday=series.intraday),
            "to": last,
            "to_ist": ist_label(last, intraday=series.intraday),
            "bars": len(series.bars),
            "last_bar_incomplete": series.last_incomplete,
            # Swings and zones are built from this many final bars; the
            # forming bar only feeds the (provisional) last close.
            "confirmed_bars": len(series.confirmed_bars),
            "partial": series.partial,
        },
        "params": _params(prefs, names),
        "atr": clean_number(series.last_atr, 4),
        "warnings": list(series.warnings),
    }


async def _load(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    overrides: Mapping[str, Any] | None,
    *,
    from_ts: int | None,
    to_ts: int | None,
    bars: int | None,
    want_adx: bool,
    request_id: str | None,
) -> tuple[Series, AnalysisPrefs]:
    prefs = resolve_prefs(db, overrides)
    series = await load_series(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        prefs,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=want_adx,
        request_id=request_id,
    )
    return series, effective_prefs(prefs, series)


def _swings_json(series: Series, prefs: AnalysisPrefs) -> tuple[list[Any], dict[str, Any]]:
    swings = confirmed_swings(series, prefs)
    reported = swings[-prefs.max_swings_reported :]
    counts = {
        "total": len(swings),
        "reported": len(reported),
        "highs": sum(1 for s in swings if s.kind == "high"),
        "lows": sum(1 for s in swings if s.kind == "low"),
    }
    return swings, {
        "swings": [s.to_dict(intraday=series.intraday) for s in reported],
        "counts": counts,
    }


async def analyze_swings(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    overrides: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Labelled swings (HH, HL, LH, LL, equal) of one window."""
    series, prefs = await _load(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        overrides,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=False,
        request_id=request_id,
    )
    _, body = _swings_json(series, prefs)
    return {"tool": "swings", **_header(series, prefs, SWING_PARAMS), **body}


async def analyze_trend(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    overrides: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Trend state from swing structure with ADX strength and evidence."""
    series, prefs = await _load(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        overrides,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=True,
        request_id=request_id,
    )
    swings, _ = _swings_json(series, prefs)
    trend = trend_of(series, swings, prefs)
    return {
        "tool": "trend",
        **_header(series, prefs, TREND_PARAMS),
        "trend": trend.to_dict(intraday=series.intraday),
    }


async def analyze_balance(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    overrides: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Balance zones with touches and breakout direction."""
    series, prefs = await _load(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        overrides,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=False,
        request_id=request_id,
    )
    zones = confirmed_zones(series, prefs)
    return {
        "tool": "balance_zones",
        **_header(series, prefs, BALANCE_PARAMS),
        "zones": [z.to_dict(intraday=series.intraday) for z in zones],
        "count": len(zones),
    }


async def analyze_structure(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    overrides: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Summary, swings, trend and balance zones of one window from one load."""
    series, prefs = await _load(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        overrides,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=True,
        request_id=request_id,
    )
    swings, swing_body = _swings_json(series, prefs)
    trend = trend_of(series, swings, prefs)
    zones = confirmed_zones(series, prefs)
    return {
        "tool": "market_structure",
        **_header(series, prefs, (*TREND_PARAMS, *BALANCE_PARAMS)),
        "summary": summarize_bars(series.bars, intraday=series.intraday, last_atr=series.last_atr),
        **swing_body,
        "trend": trend.to_dict(intraday=series.intraday),
        "zones": [z.to_dict(intraday=series.intraday) for z in zones],
    }


async def summarize_window(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    *,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Compact OHLCV summary of a window (the chart's visible range, or the newest bars)."""
    series, prefs = await _load(
        db,
        deps,
        symbol,
        exchange,
        timeframe,
        None,
        from_ts=from_ts,
        to_ts=to_ts,
        bars=bars,
        want_adx=False,
        request_id=request_id,
    )
    return {
        "tool": "ohlcv_summary",
        **_header(series, prefs, ("atr_period",)),
        "summary": summarize_bars(series.bars, intraday=series.intraday, last_atr=series.last_atr),
    }


async def analyze_top_down(
    db: Session,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    *,
    timeframes: Sequence[str] | None = None,
    overrides: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Trend per timeframe of the top-down stack, alignment and conflicts.

    ``timeframes`` defaults to the prefs' stack, then the saved
    default_tf_stack. Custom timeframe codes are allowed.
    """
    prefs = resolve_prefs(db, overrides)
    if timeframes:
        # Validated through the prefs so the same bounds apply to a stack
        # passed by a tool call as to a saved one.
        stack = (
            AnalysisPrefs.model_validate(
                {**prefs.model_dump(), "topdown_stack": list(timeframes)}
            ).topdown_stack
            or []
        )
    else:
        stack = prefs_module.effective_stack(db, prefs)
    summary = await top_down_summary(
        symbol, exchange, stack, db, deps=deps, prefs=prefs, request_id=request_id
    )
    return {"tool": "top_down", **summary.to_dict(), "params": _params(prefs, TOPDOWN_PARAMS)}
