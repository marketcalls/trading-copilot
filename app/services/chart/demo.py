"""Deterministic structure detection for the "Demo proposals" action.

There is no Analyst agent until Phase 5, but the correction flow (select,
drag, accept, reject) needs agent drawings to work on now. These functions
compute a few proposals from real bars with simple, parameterised rules, so
every anchor is a real bar time and every price a real bar high or low:

- pivots: a bar whose high (low) is strictly above (below) the ``left``
  bars before it and at least as high (low) as the ``right`` bars after it;
- swing labels: each pivot high compared with the previous pivot high (HH or
  LH, SH for the first), and the same for lows (HL, LL, SL);
- the latest pivot high and low as resistance and support levels;
- a trend line through the last two pivot lows when they rise, else through
  the last two pivot highs when they fall;
- the most recent balance range: the longest run of at least ``min_bars``
  bars ending nearest to now whose high-low range stays within ``max_pct``
  of its midpoint.

Phase 5 replaces this with the agent; the proposals go through exactly the
same validation as any agent proposal.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.services.chart.chart_settings import DemoSettings

Bar = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Pivot:
    index: int
    time: int
    price: float
    kind: str  # "high" or "low"


def find_pivots(bars: Sequence[Bar], left: int, right: int) -> list[Pivot]:
    """Fractal pivots, oldest first. The newest ``right`` bars cannot be pivots yet."""
    pivots: list[Pivot] = []
    for i in range(left, len(bars) - right):
        high, low = float(bars[i]["high"]), float(bars[i]["low"])
        before = bars[i - left : i]
        after = bars[i + 1 : i + 1 + right]
        if all(high > float(b["high"]) for b in before) and all(
            high >= float(b["high"]) for b in after
        ):
            pivots.append(Pivot(i, int(bars[i]["time"]), high, "high"))
        if all(low < float(b["low"]) for b in before) and all(
            low <= float(b["low"]) for b in after
        ):
            pivots.append(Pivot(i, int(bars[i]["time"]), low, "low"))
    return pivots


def label_swings(pivots: Sequence[Pivot]) -> list[tuple[Pivot, str]]:
    """Each pivot with its swing label, oldest first."""
    labelled: list[tuple[Pivot, str]] = []
    last: dict[str, Pivot] = {}
    for pivot in pivots:
        previous = last.get(pivot.kind)
        if pivot.kind == "high":
            label = "SH" if previous is None else ("HH" if pivot.price > previous.price else "LH")
        else:
            label = "SL" if previous is None else ("HL" if pivot.price > previous.price else "LL")
        labelled.append((pivot, label))
        last[pivot.kind] = pivot
    return labelled


def find_balance(bars: Sequence[Bar], min_bars: int, max_pct: float) -> tuple[int, int] | None:
    """(first, last) index of the most recent balance range, or None."""
    n = len(bars)
    if n < min_bars:
        return None

    def fits(first: int, last: int) -> bool:
        window = bars[first : last + 1]
        high = max(float(b["high"]) for b in window)
        low = min(float(b["low"]) for b in window)
        mid = (high + low) / 2
        return mid > 0 and (high - low) / mid * 100 <= max_pct

    for last in range(n - 1, min_bars - 2, -1):
        first = last - min_bars + 1
        if not fits(first, last):
            continue
        while first > 0 and fits(first - 1, last):
            first -= 1
        while last < n - 1 and fits(first, last + 1):
            last += 1
        return first, last
    return None


def _point(time: int, price: float) -> dict[str, Any]:
    return {"time": time, "price": price, "price_source": "tool"}


def _fmt(price: float) -> str:
    return f"{price:.2f}" if abs(price) >= 1 else f"{price:.4f}"


def build_proposals(
    bars: Sequence[Bar], timeframe: str, params: DemoSettings
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Proposal items (propose() input) and the evidence behind them."""
    pivots = find_pivots(bars, params.pivot_left, params.pivot_right)
    highs = [p for p in pivots if p.kind == "high"]
    lows = [p for p in pivots if p.kind == "low"]
    items: list[dict[str, Any]] = []

    if highs:
        top = highs[-1]
        items.append(
            {
                "tool": "hline",
                "semantic": "resistance",
                "points": [_point(top.time, top.price)],
                "label": f"Swing high {_fmt(top.price)}",
                "note": "Latest confirmed pivot high.",
            }
        )
    if lows:
        bottom = lows[-1]
        items.append(
            {
                "tool": "hline",
                "semantic": "support",
                "points": [_point(bottom.time, bottom.price)],
                "label": f"Swing low {_fmt(bottom.price)}",
                "note": "Latest confirmed pivot low.",
            }
        )

    line: tuple[Pivot, Pivot, str] | None = None
    if len(lows) >= 2 and lows[-1].price > lows[-2].price:
        line = (lows[-2], lows[-1], "trend_up")
    elif len(highs) >= 2 and highs[-1].price < highs[-2].price:
        line = (highs[-2], highs[-1], "trend_down")
    elif len(lows) >= 2:
        line = (lows[-2], lows[-1], "trend")
    if line is not None:
        first, second, semantic = line
        items.append(
            {
                "tool": "trendline",
                "semantic": semantic,
                "points": [_point(first.time, first.price), _point(second.time, second.price)],
                "label": "Trend through last two pivots",
                "visible_on": [timeframe],
            }
        )

    balance = find_balance(bars, params.balance_min_bars, params.balance_max_range_pct)
    if balance is not None:
        first_i, last_i = balance
        window = bars[first_i : last_i + 1]
        high = max(float(b["high"]) for b in window)
        low = min(float(b["low"]) for b in window)
        items.append(
            {
                "tool": "zone",
                "semantic": "balance",
                "points": [
                    _point(int(bars[first_i]["time"]), high),
                    _point(int(bars[last_i]["time"]), low),
                ],
                "label": f"Balance {last_i - first_i + 1} bars",
            }
        )

    if params.max_swing_markers:
        for pivot, label in label_swings(pivots)[-params.max_swing_markers :]:
            items.append(
                {
                    "tool": "swing",
                    "semantic": label,
                    "points": [_point(pivot.time, pivot.price)],
                    "label": label,
                    "visible_on": [timeframe],
                }
            )

    evidence = {
        "bars": len(bars),
        "first_bar": int(bars[0]["time"]) if bars else None,
        "last_bar": int(bars[-1]["time"]) if bars else None,
        "pivots": len(pivots),
        "balance": list(balance) if balance else None,
        "params": params.model_dump(),
    }
    return items, evidence
