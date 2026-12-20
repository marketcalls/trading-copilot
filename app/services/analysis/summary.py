"""Compact OHLCV summary of a window: the numbers an agent turn starts from.

The Analyst reads this for the visible range and for each higher timeframe
instead of raw bars: a few dozen numbers instead of hundreds of rows keeps
the context small, and every number here is exact arithmetic on the bars
(ATR comes from the SDK through the loader, never from here).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.services.analysis.models import Bar, clean_number, clean_price, ist_label

# Closes listed at the end of a summary so the agent sees the latest path.
RECENT_CLOSES = 5


def summarize_bars(
    bars: Sequence[Bar],
    *,
    intraday: bool,
    last_atr: float | None = None,
) -> dict[str, Any]:
    """Open, high, low, close, change, range position and volume of ``bars``."""
    if not bars:
        return {"bars": 0}
    first, last = bars[0], bars[-1]
    high_bar = max(bars, key=lambda b: (float(b["high"]), -int(b["time"])))
    low_bar = min(bars, key=lambda b: (float(b["low"]), int(b["time"])))
    open_ = float(first["open"])
    close = float(last["close"])
    high, low = float(high_bar["high"]), float(low_bar["low"])
    span = high - low
    volumes = [float(b.get("volume") or 0.0) for b in bars]
    change = close - open_
    return {
        "bars": len(bars),
        "first_time": int(first["time"]),
        "first_time_ist": ist_label(int(first["time"]), intraday=intraday),
        "last_time": int(last["time"]),
        "last_time_ist": ist_label(int(last["time"]), intraday=intraday),
        "open": clean_price(open_),
        "high": clean_price(high),
        "high_time": int(high_bar["time"]),
        "high_time_ist": ist_label(int(high_bar["time"]), intraday=intraday),
        "low": clean_price(low),
        "low_time": int(low_bar["time"]),
        "low_time_ist": ist_label(int(low_bar["time"]), intraday=intraday),
        "close": clean_price(close),
        "change": clean_price(change),
        "change_pct": clean_number(change / open_ * 100 if open_ else None, 2),
        "range_pct": clean_number(span / low * 100 if low > 0 else None, 2),
        # 0 at the window low, 1 at the window high.
        "close_position": clean_number((close - low) / span if span > 0 else None, 3),
        "avg_volume": clean_number(sum(volumes) / len(volumes), 2),
        "last_volume": clean_number(volumes[-1], 2),
        "atr": clean_number(last_atr, 4),
        "atr_pct": clean_number(last_atr / close * 100 if last_atr and close else None, 3),
        "recent_closes": [clean_price(float(b["close"])) for b in bars[-RECENT_CLOSES:]],
    }
