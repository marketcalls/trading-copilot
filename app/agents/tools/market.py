"""Market data tools: timeframes, bars, symbol search and quotes (read-only)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from app.agents.env import ToolEnv, ToolError, ToolOutput
from app.agents.tools.common import bars_window, check_count, label, now, pref, target

# Bars the model sees in get_ohlcv's compact view; all of them are stored
# for render_chart and render_table.
RECENT_BARS_SHOWN: Final = 20
MAX_SEARCH_RESULTS: Final = 25


def summarize(bars: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Exact statistics of a bar list (the analysis summary when available)."""
    if not bars:
        return {"bars": 0}
    try:
        from app.services.analysis.models import is_intraday_bars
        from app.services.analysis.summary import summarize_bars
    except ImportError:
        first, last = bars[0], bars[-1]
        return {
            "bars": len(bars),
            "first_time": first["time"],
            "last_time": last["time"],
            "open": first["open"],
            "high": max(float(b["high"]) for b in bars),
            "low": min(float(b["low"]) for b in bars),
            "close": last["close"],
        }
    return summarize_bars(bars, intraday=is_intraday_bars(bars))


def _compact_bar(bar: dict[str, Any]) -> dict[str, Any]:
    keys = ("time", "open", "high", "low", "close", "volume")
    out = {k: bar.get(k) for k in keys}
    out["label"] = label(bar.get("time"))
    if bar.get("incomplete"):
        out["incomplete"] = True
    return out


async def list_timeframes(env: ToolEnv) -> ToolOutput:
    """List the timeframes available for charts and analysis.

    Broker, resampled (W, M) and saved custom timeframes, shortest bar first.
    """
    from app.services import timeframe_service

    rows = timeframe_service.list_timeframes(env.db, available_only=True)
    items = [{"code": r.code, "display": r.display, "source": r.source} for r in rows]
    return ToolOutput({"timeframes": items}, summary=f"{len(items)} timeframes")


async def create_custom_timeframe(env: ToolEnv, code: str) -> ToolOutput:
    """Save a custom timeframe such as 75m, 2H, 4H, 2D, 2W or Q, so it can be charted.

    Args:
        code: The timeframe code. Lower-case m is minutes, upper-case M is months.
    """
    from app.services import timeframe_service

    canonical = timeframe_service.canonical_code(code)
    existing = timeframe_service.existing_conflict(env.db, canonical)
    if existing is not None:
        return ToolOutput(
            {"code": existing.code, "created": False, "source": existing.source},
            summary=f"{existing.code} already exists",
        )
    row = timeframe_service.create_custom_timeframe(env.db, code)
    return ToolOutput(
        {"code": row.code, "created": True, "base": row.base_code, "source": row.source},
        summary=f"custom timeframe {row.code} saved (built from {row.base_code})",
    )


async def get_ohlcv(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    from_time: int | None = None,
    to_time: int | None = None,
) -> ToolOutput:
    """Get OHLCV bars with exact summary statistics.

    You see the summary and the newest bars; every bar is stored under the
    result id, so pass that id to render_chart or render_table to show them.

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code such as NSE or NSE_INDEX; defaults to the chart's.
        timeframe: Timeframe code such as D, 1h, 75m or W; defaults to the chart's.
        bars: How many of the newest bars; defaults to the saved analysis window.
        from_time: Optional window start, UTC epoch seconds.
        to_time: Optional window end, UTC epoch seconds.
    """
    sym, ex, tf = target(env, symbol, exchange, timeframe)
    count = check_count(bars, "bars", default=int(pref(env, "analysis_bars", 300)))
    if from_time is not None and to_time is not None:
        start, end = int(from_time), int(to_time)
        if start > end:
            raise ToolError("from_time must not be after to_time")
    else:
        start, end = bars_window(env, tf, ex, count, to_time)
    result = await env.ohlcv.get_bars(env.db, sym, ex, tf, start, end)
    rows = [dict(b) for b in result.bars]
    if from_time is None:
        rows = rows[-count:]
    if not rows:
        errors = getattr(result.stats, "errors", None) or []
        reason = errors[0].get("message") if errors else "no bars in this window"
        raise ToolError(f"no bars for {sym} {ex} {tf}: {reason}")
    timeframe_used = str(getattr(getattr(result, "key", None), "interval", tf))
    summary = summarize(rows)
    data = {
        "symbol": sym,
        "exchange": ex,
        "timeframe": timeframe_used,
        "count": len(rows),
        "last_incomplete": bool(getattr(result, "last_incomplete", False)),
        "partial": bool(getattr(result, "partial", False)),
        "summary": summary,
        "bars": rows,
    }
    view = {k: v for k, v in data.items() if k != "bars"}
    view["recent_bars"] = [_compact_bar(b) for b in rows[-RECENT_BARS_SHOWN:]]
    notes = []
    if len(rows) > RECENT_BARS_SHOWN:
        notes.append(f"showing the newest {RECENT_BARS_SHOWN} of {len(rows)} bars; all are stored")
    return ToolOutput(
        data,
        summary=f"{len(rows)} {timeframe_used} bars of {sym} {ex}",
        model_view=view,
        notes=notes,
    )


def _market(env: ToolEnv) -> Any:
    if env.market is None:
        raise ToolError("quotes and symbol search are not available in this build")
    return env.market


async def search_symbol(env: ToolEnv, query: str, exchange: str | None = None) -> ToolOutput:
    """Search instruments by name or symbol.

    Args:
        query: Part of a symbol or company name, for example RELIANCE or NIFTY.
        exchange: Optional exchange filter such as NSE, NFO or MCX.
    """
    if not query or not query.strip():
        raise ToolError("query is required")
    found = await _market(env).search_symbol(query, exchange)
    results = list(found.get("results") or [])
    data = {**found, "results": results[:MAX_SEARCH_RESULTS]}
    notes = []
    if len(results) > MAX_SEARCH_RESULTS:
        notes.append(f"showing {MAX_SEARCH_RESULTS} of {len(results)} matches; refine the query")
    return ToolOutput(data, summary=f"{len(results)} matches for {query!r}", notes=notes)


async def get_quote(env: ToolEnv, symbol: str | None = None, exchange: str | None = None) -> ToolOutput:
    """Get the latest quote (last price, change, day range) of an instrument.

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
    """
    sym, ex, _ = target(env, symbol, exchange, None)
    quote = await _market(env).get_quote(sym, ex)
    return ToolOutput(
        {"symbol": sym, "exchange": ex, **quote}, summary=f"quote for {sym} {ex}"
    )


async def get_current_month(
    env: ToolEnv, symbol: str | None = None, exchange: str | None = None
) -> ToolOutput:
    """Get the underlying and its current-month futures contract (there are no continuous futures).

    For NSE:RELIANCE or NSE_INDEX:NIFTY this is the NFO future expiring
    soonest that still trades (on its expiry day it stays current until
    its session closes); MCX and CDS work the same way with an exact base
    match (GOLD never becomes GOLDM); CRYPTO uses the perpetual when listed.

    Args:
        symbol: Underlying or contract symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
    """
    from app.services import contracts

    sym, ex, _ = target(env, symbol, exchange, None)
    pair = await contracts.resolve_pair(_market(env), sym, ex, now=now(env))
    if pair is None:
        raise ToolError(f"{sym} on {ex} has no current-month rule (an option or a cash-only market)")
    data = pair.to_dict()
    contract = data.get("contract")
    summary = (
        f"current month of {pair.base}: {contract['symbol']} {contract['exchange']}"
        if contract
        else f"no listed future of {pair.base}"
    )
    return ToolOutput(data, summary=summary, notes=[pair.note] if pair.note else [])


TOOLS = (
    list_timeframes,
    create_custom_timeframe,
    get_ohlcv,
    search_symbol,
    get_quote,
    get_current_month,
)
