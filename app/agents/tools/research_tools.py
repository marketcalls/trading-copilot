"""The Research agent's tools: read-only market data across several instruments.

The Research agent (app/agents/research.py) gets the Analyst's read-only
data tools (bars, quotes, symbol search, indicators, the deterministic
analysis tools, the render tools) and four of its own:

* ``compare_symbols``: one window of bars per symbol and the arithmetic of
  a comparison done here, never by the model (change in percent over the
  window, high, low, range, distance from the high, average volume, the
  rank, and relative strength against an optional benchmark);
* ``get_quotes``: the latest quotes of several instruments in one request;
* ``get_symbol_info``: reference data of one instrument;
* ``get_expiry_dates``: the listed expiries of a futures or options
  underlying.

Nothing here writes: no chart drawing, no indicator pinned to the chart, no
custom timeframe saved, no memory, no order. :func:`build_research_tools`
checks every name against ``safety.RESEARCH_TOOLS`` before the agent sees
any of them, and every new tool's results are data results (they may back a
fact and fill a block, app/agents/tool_kinds.py ``RESEARCH_DATA_TOOLS``).
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final

from app.agents import safety
from app.agents.env import ToolEnv, ToolError, ToolImpl, ToolOutput, bind_tool
from app.agents.tools import analysis, indicators, market, render
from app.agents.tools.common import bars_window, check_count, label, target
from app.services.chart.common import series_identity
from app.services.chart.errors import ChartValidationError

MAX_SYMBOLS: Final = 10
DEFAULT_COMPARE_BARS: Final = 20
MAX_COMPARE_BARS: Final = 500


def _split(item: str, default_exchange: str | None) -> tuple[str, str]:
    """(symbol, exchange) of "SYMBOL" or "EXCHANGE:SYMBOL", normalised; ToolError otherwise."""
    text = str(item or "").strip()
    if ":" in text:
        exchange, _, symbol = text.partition(":")
    else:
        symbol, exchange = text, default_exchange or ""
    if not symbol.strip():
        raise ToolError(f"empty symbol in {item!r}")
    if not exchange.strip():
        raise ToolError(f"no exchange for {item!r}; pass exchange or write EXCHANGE:SYMBOL")
    try:
        return series_identity(symbol.strip(), exchange.strip())
    except ChartValidationError as exc:
        raise ToolError(f"{item!r}: {exc.message}") from exc


def _instruments(
    env: ToolEnv, symbols: Sequence[str], exchange: str | None
) -> list[tuple[str, str]]:
    if not symbols:
        raise ToolError("give at least one symbol")
    default = exchange or env.exchange or None
    out: list[tuple[str, str]] = []
    for item in symbols:
        pair = _split(item, default)
        if pair not in out:
            out.append(pair)
    if len(out) > MAX_SYMBOLS:
        raise ToolError(f"compare at most {MAX_SYMBOLS} symbols in one call")
    return out


def _pct(new: float, old: float) -> float | None:
    if not old or not math.isfinite(new) or not math.isfinite(old):
        return None
    return round((new - old) / old * 100.0, 2)


def _float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def window_stats(bars: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Exact statistics of one window of bars (oldest first). Needs two bars."""
    closes = [_float(b.get("close")) for b in bars]
    highs = [_float(b.get("high")) for b in bars]
    lows = [_float(b.get("low")) for b in bars]
    if len(bars) < 2 or any(v is None for v in (*closes, *highs, *lows)):
        raise ValueError("the window needs at least two complete bars")
    first, last = float(closes[0]), float(closes[-1])  # type: ignore[arg-type]
    high = max(float(h) for h in highs)  # type: ignore[arg-type]
    low = min(float(lo) for lo in lows)  # type: ignore[arg-type]
    volumes = [_float(b.get("volume")) for b in bars]
    known = [v for v in volumes if v is not None and v >= 0]
    return {
        "bars": len(bars),
        "first_time": bars[0].get("time"),
        "first_label": label(bars[0].get("time")),
        "last_time": bars[-1].get("time"),
        "last_label": label(bars[-1].get("time")),
        "first_close": first,
        "last_close": last,
        "change": round(last - first, 4),
        "change_pct": _pct(last, first),
        "high": high,
        "low": low,
        "range_pct": _pct(high, low),
        "from_high_pct": _pct(last, high),
        "avg_volume": round(sum(known) / len(known)) if known else None,
        "last_incomplete": bool(bars[-1].get("incomplete")),
    }


async def _window(
    env: ToolEnv, symbol: str, exchange: str, timeframe: str, count: int
) -> list[dict[str, Any]]:
    start, end = bars_window(env, timeframe, exchange, count)
    result = await env.ohlcv.get_bars(env.db, symbol, exchange, timeframe, start, end)
    return [dict(b) for b in result.bars][-count:]


def _span(stats: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """The identity of a window: its bar count and its first and last bar times."""
    return (stats.get("bars"), stats.get("first_time"), stats.get("last_time"))


def _describe(stats: Mapping[str, Any]) -> str:
    return f"{stats.get('bars')} bars from {stats.get('first_label')} to {stats.get('last_label')}"


def _reference(rows: Sequence[Mapping[str, Any]], count: int) -> Mapping[str, Any]:
    """The window the rows must share when there is no benchmark.

    The most common window wins (a full window first, then the newest), so
    one short or stale symbol is flagged rather than every other symbol.
    """
    tally: dict[tuple[Any, Any, Any], int] = {}
    for row in rows:
        tally[_span(row)] = tally.get(_span(row), 0) + 1
    best = max(
        rows,
        key=lambda r: (
            tally[_span(r)],
            r.get("bars") == count,
            r.get("last_time") or 0,
        ),
    )
    return best


def align_rows(
    rows: list[dict[str, Any]], reference: Mapping[str, Any], *, against: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(aligned rows, mismatched rows as errors).

    A comparison is only exact when every window covers the same bars: a
    symbol listed recently, on another holiday calendar or session hours,
    halted, or with a stale last bar would otherwise be ranked (and given a
    relative strength) over a different period than the others.
    """
    aligned: list[dict[str, Any]] = []
    mismatched: list[dict[str, Any]] = []
    for row in rows:
        if _span(row) == _span(reference):
            aligned.append(row)
            continue
        mismatched.append(
            {
                "symbol": row["symbol"],
                "exchange": row["exchange"],
                "error": (
                    f"window mismatch: its window covers {_describe(row)}, "
                    f"{against} covers {_describe(reference)}; left out of the ranking"
                ),
                "window_mismatch": True,
            }
        )
    return aligned, mismatched


async def compare_symbols(
    env: ToolEnv,
    symbols: list[str],
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    benchmark: str | None = None,
) -> ToolOutput:
    """Compare instruments over the same window of bars: change, range, rank, relative strength.

    The server does the arithmetic. Only windows covering the same bars (as
    the benchmark's, or as most symbols') are ranked; any other symbol is
    listed in errors with a window mismatch reason. Each row has change_pct over the window,
    high, low, range_pct, from_high_pct, avg_volume and rank (1 is the
    strongest change); with a benchmark, rs_pct is the row's change_pct
    minus the benchmark's. Show the rows with render_table (path "rows").

    Args:
        symbols: 1 to 10 symbols, each "SYMBOL" or "EXCHANGE:SYMBOL", e.g. ["RELIANCE", "NSE:TCS"].
        exchange: Exchange for symbols written without one; defaults to the chart's.
        timeframe: Timeframe code such as D, W or 1h; defaults to the chart's.
        bars: How many of the newest bars form the window (2 to 500); default 20.
        benchmark: Optional benchmark, e.g. "NSE_INDEX:NIFTY", for relative strength.
    """
    pairs = _instruments(env, symbols, exchange)
    _, _, tf = target(env, pairs[0][0], pairs[0][1], timeframe)
    count = check_count(bars, "bars", default=DEFAULT_COMPARE_BARS, ceiling=MAX_COMPARE_BARS)
    if count < 2:
        raise ToolError("bars must be at least 2")
    bench: dict[str, Any] | None = None
    if benchmark:
        b_sym, b_ex = _split(benchmark, exchange or env.exchange or None)
        b_rows = await _window(env, b_sym, b_ex, tf, count)
        try:
            bench = {"symbol": b_sym, "exchange": b_ex, **window_stats(b_rows)}
        except ValueError as exc:
            raise ToolError(f"benchmark {b_sym} {b_ex}: {exc}") from exc
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for symbol, ex in pairs:
        try:
            window = await _window(env, symbol, ex, tf, count)
            stats = window_stats(window)
        except ToolError:
            raise
        except Exception as exc:  # one bad symbol must not cost the comparison
            from app.services.llm.errors import safe_message

            errors.append({"symbol": symbol, "exchange": ex, "error": safe_message(exc, limit=200)})
            continue
        rows.append({"symbol": symbol, "exchange": ex, **stats})
    if not rows:
        raise ToolError("no symbol had bars for this window", hints={"errors": errors})
    # Rank and relative strength only over windows that cover the same bars.
    reference = bench if bench is not None else _reference(rows, count)
    rows, mismatched = align_rows(
        rows, reference, against="the benchmark's window" if bench is not None else "most symbols' window"
    )
    errors.extend(mismatched)
    if not rows:
        raise ToolError(
            "no symbol's window covers the same bars as the benchmark", hints={"errors": errors}
        )
    for row in rows:
        if (
            bench is not None
            and row["change_pct"] is not None
            and bench["change_pct"] is not None
        ):
            row["rs_pct"] = round(row["change_pct"] - bench["change_pct"], 2)
    ranked = sorted(
        rows,
        key=lambda r: (r["change_pct"] is None, -(r["change_pct"] or 0.0), r["symbol"]),
    )
    for index, row in enumerate(ranked, start=1):
        row["rank"] = index
    data = {
        "timeframe": tf,
        "bars": count,
        "rows": ranked,
        "benchmark": bench,
        "errors": errors,
    }
    leader = ranked[0]
    summary = (
        f"{len(ranked)} symbols over {count} {tf} bars; strongest {leader['symbol']} "
        f"({leader['change_pct']}%)"
    )
    notes: list[str] = []
    missing = len(errors) - len(mismatched)
    if missing:
        notes.append(f"{missing} symbol(s) had no bars; see errors")
    if mismatched:
        notes.append(
            f"window_mismatch: {len(mismatched)} symbol(s) cover a different period and were "
            "left out of the ranking and relative strength; see errors"
        )
    return ToolOutput(data, summary=summary, notes=notes)


def _market(env: ToolEnv) -> Any:
    if env.market is None:
        raise ToolError("quotes and reference data are not available in this build")
    return env.market


async def get_quotes(env: ToolEnv, symbols: list[str], exchange: str | None = None) -> ToolOutput:
    """Get the latest quotes of several instruments at once (last price, day range, change).

    Each row has ltp, open, high, low, prev_close, change and change_pct
    (from ltp and prev_close, computed by the server). Show them with
    render_table (path "quotes").

    Args:
        symbols: 1 to 10 symbols, each "SYMBOL" or "EXCHANGE:SYMBOL".
        exchange: Exchange for symbols written without one; defaults to the chart's.
    """
    pairs = _instruments(env, symbols, exchange)
    answer = await _market(env).get_quotes(pairs)
    quotes: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for row in answer:
        if row.get("error"):
            errors.append({k: row.get(k) for k in ("symbol", "exchange", "error")})
            continue
        ltp, prev = _float(row.get("ltp")), _float(row.get("prev_close"))
        change = round(ltp - prev, 4) if ltp is not None and prev else None
        quotes.append(
            {
                **row,
                "change": change,
                "change_pct": _pct(ltp, prev) if ltp is not None and prev else None,
            }
        )
    if not quotes:
        raise ToolError("no quotes were returned", hints={"errors": errors})
    return ToolOutput(
        {"quotes": quotes, "errors": errors},
        summary=f"quotes for {len(quotes)} of {len(pairs)} instruments",
    )


async def get_symbol_info(env: ToolEnv, symbol: str, exchange: str | None = None) -> ToolOutput:
    """Get reference data of one instrument: name, instrument type, tick size and lot size.

    Args:
        symbol: Trading symbol, for example RELIANCE or NIFTY30DEC26FUT.
        exchange: Exchange code; defaults to the chart's.
    """
    sym, ex = _split(symbol, exchange or env.exchange or None)
    info = await _market(env).get_symbol_info(sym, ex)
    return ToolOutput(info, summary=f"reference data of {sym} {ex}")


async def get_expiry_dates(
    env: ToolEnv,
    symbol: str,
    exchange: str = "NFO",
    instrument_type: str = "options",
) -> ToolOutput:
    """List the expiry dates of a futures or options underlying, soonest first.

    Args:
        symbol: The underlying, for example NIFTY, BANKNIFTY or RELIANCE.
        exchange: An F&O exchange: NFO (default), BFO, MCX, CDS, BCD or NCDEX.
        instrument_type: "options" (default) or "futures".
    """
    sym, ex = _split(symbol, exchange)
    answer = await _market(env).get_expiries(sym, ex, instrument_type)
    rows = [{"expiry": value, "index": i + 1} for i, value in enumerate(answer.get("expiries", []))]
    data = {**answer, "rows": rows}
    return ToolOutput(
        data, summary=f"{len(rows)} {answer.get('instrument_type')} expiries of {sym} {ex}"
    )


# The Analyst's read-only data tools the Research agent shares. Chart,
# drawing, custom timeframe, image, lesson and indicator-pinning tools are
# left out on purpose: research never changes what is on the chart.
SHARED_TOOLS: Final[tuple[ToolImpl, ...]] = (
    market.list_timeframes,
    market.get_ohlcv,
    market.search_symbol,
    market.get_quote,
    market.get_current_month,
    indicators.list_indicators,
    indicators.describe_indicator,
    indicators.compute_indicator,
    *analysis.TOOLS,
    *render.TOOLS,
)
OWN_TOOLS: Final[tuple[ToolImpl, ...]] = (
    compare_symbols,
    get_quotes,
    get_symbol_info,
    get_expiry_dates,
)
ALL_TOOLS: Final[tuple[ToolImpl, ...]] = (*SHARED_TOOLS, *OWN_TOOLS)


def tool_names() -> list[str]:
    return [impl.__name__ for impl in ALL_TOOLS]


def build_research_tools(env: ToolEnv) -> list[Callable[..., Awaitable[str]]]:
    """Every Research tool bound to ``env``. Raises UnsafeToolError on a bad name."""
    safety.check_research_tool_names(tool_names())
    return [bind_tool(env, impl) for impl in ALL_TOOLS]
