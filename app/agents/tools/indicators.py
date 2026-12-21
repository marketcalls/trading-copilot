"""Indicator tools: the SDK catalogue only (openalgo.ta), never hand-written maths."""

from __future__ import annotations

from typing import Any, Final

from app.agents.env import ToolEnv, ToolError, ToolOutput
from app.agents.tools.common import check_count, label, pref, target

# Values per output the model sees; all are stored for render_chart.
RECENT_VALUES_SHOWN: Final = 10


def _catalog(env: ToolEnv) -> Any:
    if env.catalog is not None:
        return env.catalog
    from app.services.indicator_catalog import get_catalog

    return get_catalog()


async def list_indicators(
    env: ToolEnv, category: str | None = None, search: str | None = None
) -> ToolOutput:
    """List indicators of the SDK catalogue (name, display name, category).

    Args:
        category: Optional category key: trend, momentum, volatility, volume,
            oscillators, directional, statistics, price_transform or helpers.
        search: Optional text to match in the name or display name.
    """
    from app.services import indicator_service

    items = indicator_service.list_indicators(category, search, catalog=_catalog(env))
    compact = [
        {k: item.get(k) for k in ("name", "display_name", "category", "plot", "available")}
        for item in items
    ]
    # The model sees every name, grouped by category as one string per
    # category: the full catalogue fits easily that way, and a list cut by
    # the generic compaction would hide ema, rsi or atr and invite guessing.
    by_category: dict[str, list[str]] = {}
    for item in compact:
        if item.get("available") is False:
            continue
        by_category.setdefault(str(item.get("category") or "other"), []).append(
            str(item.get("name"))
        )
    view = {
        "count": sum(len(names) for names in by_category.values()),
        "by_category": {key: ", ".join(names) for key, names in sorted(by_category.items())},
        "note": "names only; describe_indicator gives parameters, outputs and warm-up",
    }
    unavailable = len(compact) - view["count"]
    if unavailable:
        view["unavailable"] = unavailable
    return ToolOutput(
        {"indicators": compact}, summary=f"{len(compact)} indicators", model_view=view
    )


async def describe_indicator(env: ToolEnv, name: str) -> ToolOutput:
    """Describe one indicator: parameters with defaults and bounds, outputs, warm-up.

    Args:
        name: Catalogue name such as ema, rsi, atr, adx or supertrend.
    """
    from app.services import indicator_service

    info = indicator_service.describe_indicator(name.strip().lower(), catalog=_catalog(env))
    return ToolOutput(info, summary=f"{info.get('display_name', name)} described")


async def compute_indicator(
    env: ToolEnv,
    name: str,
    params: dict | None = None,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
) -> ToolOutput:
    """Compute an SDK indicator on the bars of any timeframe (custom ones too).

    You see the newest values; every value is stored under the result id for
    render_chart (as an indicator series) or render_table.

    Args:
        name: Catalogue name such as ema, rsi, atr, adx.
        params: Parameters by name, for example {"period": 14}; defaults when omitted.
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
        timeframe: Timeframe code; defaults to the chart's.
        bars: How many of the newest values; defaults to the saved analysis window.
    """
    sym, ex, tf = target(env, symbol, exchange, timeframe)
    count = check_count(bars, "bars", default=int(pref(env, "analysis_bars", 300)))
    result = await env.indicators.compute_indicator(
        env.db, sym, ex, tf, name.strip().lower(), dict(params or {}), bars=count
    )
    times = list(result.get("time") or [])
    outputs = result.get("outputs") or {}
    recent: dict[str, Any] = {}
    for output, values in outputs.items():
        pairs = list(zip(times, values, strict=False))[-RECENT_VALUES_SHOWN:]
        recent[output] = [{"time": t, "label": label(t), "value": v} for t, v in pairs]
    view = {
        "symbol": result.get("symbol"),
        "exchange": result.get("exchange"),
        "timeframe": result.get("timeframe"),
        "indicator": result.get("indicator"),
        "params": result.get("params"),
        "outputs": list(outputs),
        "count": len(times),
        "recent": recent,
        "meta": result.get("meta"),
    }
    return ToolOutput(
        result,
        summary=f"{result.get('indicator', name)} on {sym} {tf}: {len(times)} values",
        model_view=view,
    )


async def add_indicator_to_chart(
    env: ToolEnv,
    name: str,
    params: dict | None = None,
    scope_timeframe: str | None = None,
) -> ToolOutput:
    """Pin an SDK indicator to the user's chart of the current symbol.

    Args:
        name: Catalogue name such as ema or rsi.
        params: Parameters by name; defaults when omitted.
        scope_timeframe: Show it only on this timeframe; on every timeframe when omitted.
    """
    from app.services.chart import chart_indicator_service

    sym, ex, _ = target(env)
    added = chart_indicator_service.add_indicator(
        env.db,
        env.user_id,
        sym,
        ex,
        name,
        params,
        scope_timeframe=scope_timeframe,
        author="agent",
        catalog=_catalog(env),
    )
    env.emit("chart_changed", {"reason": "indicator_added", "indicator_id": added["id"]})
    return ToolOutput(added, summary=f"{added.get('display_name', name)} added to the chart")


async def remove_indicator(env: ToolEnv, indicator_id: int) -> ToolOutput:
    """Remove a pinned indicator from the chart. Only do this when the user asks.

    Args:
        indicator_id: The indicator id from get_chart_state.
    """
    from app.services.chart import chart_indicator_service

    sym, ex, _ = target(env)
    row = chart_indicator_service.get_row(env.db, env.user_id, indicator_id)
    if (row.symbol, row.exchange) != (sym, ex):
        raise ToolError(f"indicator {indicator_id} belongs to another symbol's chart")
    chart_indicator_service.delete_indicator(env.db, env.user_id, indicator_id)
    env.emit("chart_changed", {"reason": "indicator_removed", "indicator_id": indicator_id})
    return ToolOutput(
        {"removed": indicator_id, "name": row.name}, summary=f"{row.name} removed from the chart"
    )


TOOLS = (
    list_indicators,
    describe_indicator,
    compute_indicator,
    add_indicator_to_chart,
    remove_indicator,
)
