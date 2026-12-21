"""Helpers shared by the tool modules: defaults from the chart, windows, prefs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from app.agents.env import ToolEnv, ToolError
from app.services.chart.common import series_identity, timeframe_code
from app.services.chart.geometry import time_label

# A hard ceiling that protects the process, not analysis judgement: the
# windows themselves come from the saved analysis prefs.
MAX_BARS: Final = 2000


def now(env: ToolEnv) -> datetime:
    value = env.clock() if env.clock is not None else None
    return value if isinstance(value, datetime) else datetime.now(UTC)


def target(
    env: ToolEnv,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
) -> tuple[str, str, str]:
    """(symbol, exchange, timeframe), each defaulting to the chart's."""
    sym = symbol if symbol not in (None, "") else env.symbol
    ex = exchange if exchange not in (None, "") else env.exchange
    tf = timeframe if timeframe not in (None, "") else env.timeframe
    if not sym or not ex:
        raise ToolError("no symbol is loaded on the chart; ask the user which instrument to use")
    sym, ex = series_identity(sym, ex)
    return sym, ex, timeframe_code(tf or "D")


def analysis_prefs(env: ToolEnv) -> Any | None:
    """The saved analysis prefs, or None while that module is unavailable."""
    try:
        from app.services.analysis.prefs import get_analysis_prefs
    except ImportError:
        return None
    return get_analysis_prefs(env.db)


def pref(env: ToolEnv, name: str, fallback: Any) -> Any:
    prefs = analysis_prefs(env)
    value = getattr(prefs, name, None) if prefs is not None else None
    return fallback if value is None else value


def bars_window(
    env: ToolEnv, timeframe: str, exchange: str, bars: int, to_ts: int | None = None
) -> tuple[int, int]:
    """[from, to] wide enough for ``bars`` bars of ``timeframe`` ending at ``to_ts``."""
    from app.services.indicator_service import approx_lookback_seconds

    end = to_ts if to_ts is not None else int(now(env).timestamp())
    # The estimate is generous on purpose (holidays); callers keep the newest bars.
    span = approx_lookback_seconds(env.db, timeframe, exchange, bars)
    return max(0, end - span), end


def label(ts: Any) -> str | None:
    return time_label(int(ts)) if isinstance(ts, int) and not isinstance(ts, bool) else None


def check_count(value: int | None, what: str, *, default: int, ceiling: int = MAX_BARS) -> int:
    if value is None:
        return min(default, ceiling)
    if isinstance(value, bool) or value < 1:
        raise ToolError(f"{what} must be a positive whole number")
    return min(int(value), ceiling)
