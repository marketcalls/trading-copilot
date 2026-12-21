"""Deterministic analysis tools: swings, trend, balance zones, top-down.

All arithmetic happens in app/services/analysis (the facades in service.py);
these tools only pick the target, pass the model's optional overrides
(validated there against the saved prefs' bounds) and store the JSON.
Parameters left out come from the saved ``analysis_prefs``, never from
constants here.

When the Analyst follows an approved skill (Phase 8), that skill's tool
parameters are passed as overrides for the rest of the turn (never saved);
they win over the model's own overrides of the same key, or of a related key
that would change their effect (see skills/apply.py). Each result then
says which skill and which parameters it used (``skill``), so the answer's
trace shows exactly what shaped each number.
"""

from __future__ import annotations

from typing import Any

from app.agents.env import ToolEnv, ToolError, ToolOutput
from app.agents.tools.common import target

_OVERRIDES_DOC = (
    "Optional analysis parameters for this call only, by name (for example "
    '{"pivot_left": 5, "pivot_right": 5}); the saved preferences apply otherwise.'
)


def _deps(env: ToolEnv) -> Any:
    from app.services.analysis.loader import AnalysisDeps

    if env.clock is not None:
        return AnalysisDeps(ohlcv=env.ohlcv, indicators=env.indicators, clock=env.clock)
    return AnalysisDeps(ohlcv=env.ohlcv, indicators=env.indicators)


def _skill_overrides(
    env: ToolEnv,
    tool: str,
    overrides: dict | None,
    *,
    symbol: str,
    exchange: str,
    timeframes: list[str],
    bars_given: bool = False,
    stack_given: bool = False,
) -> tuple[dict | None, dict[str, Any] | None]:
    """The call's overrides with the followed skill's parameters, and what the skill added.

    The skill's parameters apply only when the call's target (symbol,
    exchange and every timeframe it analyses) is inside the skill's
    triggers: they were replayed there and nowhere else. Parameters that
    would not validate over the saved prefs (a combination the bounds
    refuse) are dropped and recorded, so a skill can never make a tool call
    fail.
    """
    state = env.skills
    if state is None:
        return overrides, None
    saved = None
    if state.active is not None:
        from app.services.analysis.prefs import get_analysis_prefs

        saved = get_analysis_prefs(env.db)
    merged, added = state.overrides_for(
        tool,
        overrides,
        symbol=symbol,
        exchange=exchange,
        timeframes=timeframes,
        bars_given=bars_given,
        stack_given=stack_given,
        saved=saved,
    )
    if not added:
        return overrides, None
    try:
        from app.services.analysis.service import resolve_prefs

        resolve_prefs(env.db, merged)
    except (ValueError, ImportError):
        state.drop(tool, "the skill's parameters do not validate with the saved preferences")
        return overrides, None
    return merged, added


def _topdown_stack(env: ToolEnv, timeframes: list[str] | None) -> list[str]:
    """The stack top_down_summary will analyse: the model's, the skill's, else the saved one."""
    if timeframes:
        return [str(tf) for tf in timeframes]
    state = env.skills
    active = state.active if state is not None else None
    stack = active.spec.tool_params.get("topdown_stack") if active is not None else None
    if isinstance(stack, list) and stack:
        return [str(tf) for tf in stack]
    from app.services.analysis.prefs import effective_stack, get_analysis_prefs

    # The same fallback analyze_top_down uses: the saved prefs' stack, else
    # the saved default_tf_stack.
    return effective_stack(env.db, get_analysis_prefs(env.db))


def _with_skill(env: ToolEnv, tool: str, result: dict[str, Any], added: dict | None) -> None:
    if added and env.skills is not None:
        result["skill"] = env.skills.record(tool, added)


async def _call(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        from app.services.analysis import service
        from app.services.analysis.loader import AnalysisDataError
    except ImportError as exc:
        raise ToolError("the analysis service is not available") from exc
    facade = getattr(service, name)
    try:
        result: dict[str, Any] = await facade(*args, **kwargs)
    except AnalysisDataError as exc:
        raise ToolError(str(exc), hints={"error_type": exc.error_type}) from exc
    return result


async def detect_swings(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    overrides: dict | None = None,
) -> ToolOutput:
    """Find confirmed swing highs and lows labelled HH, HL, LH, LL (or equal).

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
        timeframe: Timeframe code; defaults to the chart's.
        bars: Window size in bars; defaults to the saved analysis window.
        overrides: Optional analysis parameters for this call only, by name.
    """
    sym, ex, tf = target(env, symbol, exchange, timeframe)
    merged, added = _skill_overrides(
        env, "detect_swings", overrides, symbol=sym, exchange=ex, timeframes=[tf], bars_given=bars is not None
    )
    result = await _call(
        "analyze_swings", env.db, _deps(env), sym, ex, tf, bars=bars, overrides=merged
    )
    _with_skill(env, "detect_swings", result, added)
    counts = result.get("counts") or {}
    return ToolOutput(result, summary=f"{counts.get('reported', 0)} swings on {sym} {tf}")


async def classify_trend(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    overrides: dict | None = None,
) -> ToolOutput:
    """Classify the trend (uptrend, downtrend, sideways) from swing structure and ADX.

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
        timeframe: Timeframe code; defaults to the chart's.
        bars: Window size in bars; defaults to the saved analysis window.
        overrides: Optional analysis parameters for this call only, by name.
    """
    sym, ex, tf = target(env, symbol, exchange, timeframe)
    merged, added = _skill_overrides(
        env, "classify_trend", overrides, symbol=sym, exchange=ex, timeframes=[tf], bars_given=bars is not None
    )
    result = await _call(
        "analyze_trend", env.db, _deps(env), sym, ex, tf, bars=bars, overrides=merged
    )
    _with_skill(env, "classify_trend", result, added)
    trend = result.get("trend") or {}
    return ToolOutput(
        result,
        summary=f"{sym} {tf}: {trend.get('state', 'unknown')} ({trend.get('strength', '?')})",
    )


async def detect_balance_zones(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    overrides: dict | None = None,
) -> ToolOutput:
    """Find balance (consolidation) zones with touches and breakout direction.

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
        timeframe: Timeframe code; defaults to the chart's.
        bars: Window size in bars; defaults to the saved analysis window.
        overrides: Optional analysis parameters for this call only, by name.
    """
    sym, ex, tf = target(env, symbol, exchange, timeframe)
    merged, added = _skill_overrides(
        env, "detect_balance_zones", overrides, symbol=sym, exchange=ex, timeframes=[tf], bars_given=bars is not None
    )
    result = await _call(
        "analyze_balance", env.db, _deps(env), sym, ex, tf, bars=bars, overrides=merged
    )
    _with_skill(env, "detect_balance_zones", result, added)
    count = result.get("count", len(result.get("zones") or []))
    return ToolOutput(result, summary=f"{count} balance zones on {sym} {tf}")


async def top_down_summary(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframes: list[str] | None = None,
    overrides: dict | None = None,
) -> ToolOutput:
    """Trend per timeframe of the top-down stack, their alignment and conflicts.

    Args:
        symbol: Trading symbol; defaults to the chart's.
        exchange: Exchange code; defaults to the chart's.
        timeframes: Timeframe codes, highest first; defaults to the saved top-down stack.
        overrides: Optional analysis parameters for this call only, by name.
    """
    sym, ex, _ = target(env, symbol, exchange, None)
    # Every timeframe of the stack must be inside the skill's triggers.
    active = env.skills.active if env.skills is not None else None
    stack = _topdown_stack(env, timeframes) if active is not None else []
    merged, added = _skill_overrides(
        env,
        "top_down_summary",
        overrides,
        symbol=sym,
        exchange=ex,
        timeframes=stack,
        stack_given=bool(timeframes),
    )
    result = await _call(
        "analyze_top_down",
        env.db,
        _deps(env),
        sym,
        ex,
        timeframes=timeframes,
        overrides=merged,
    )
    _with_skill(env, "top_down_summary", result, added)
    return ToolOutput(result, summary=f"top-down {sym}: {result.get('alignment', 'unknown')}")


for _tool in (detect_swings, classify_trend, detect_balance_zones, top_down_summary):
    # One wording for every overrides parameter, kept in a single place.
    _tool.__doc__ = (_tool.__doc__ or "").replace(
        "Optional analysis parameters for this call only, by name.", _OVERRIDES_DOC
    )

TOOLS = (detect_swings, classify_trend, detect_balance_zones, top_down_summary)
