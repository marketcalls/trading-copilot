"""Balance (consolidation) zones: runs of bars that stay inside a narrow range.

How zones are found, all from ``AnalysisPrefs``:

1. Candidates. From every start bar, extend while the highest high minus
   the lowest low stays within the allowed height: ``balance_max_height_atr``
   times the ATR at the start bar (``balance_mode`` "atr"), or
   ``balance_max_range_pct`` percent of the start bar's close ("percent").
   A run of at least ``balance_min_bars`` bars is a candidate; a candidate
   that ends where an earlier one ends is contained in it and dropped.
2. Merge. Candidates that overlap in time (or sit within
   ``balance_merge_gap_bars`` of each other) and in price become one zone,
   as long as the merged height stays within
   ``balance_merge_max_height_factor`` times the allowed height. Without
   ``balance_merge`` overlapping candidates are dropped instead, oldest kept.
3. Touches. A touch of the top is a visit of the highs to within the touch
   tolerance of the zone high (``balance_touch_tolerance_atr`` times the
   zone's average ATR, or ``balance_touch_tolerance_pct`` percent of its
   mid); consecutive touching bars are one visit. Bottom touches mirror it.
   A zone needs ``balance_min_touches`` visits on each side.
4. Breakout. The first close after the zone beyond its high (low) plus
   ``balance_break_buffer_atr`` times its ATR marks it broken "up" ("down").

The newest ``balance_max_zones`` zones are returned, oldest first.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.services.analysis.models import Bar, BreakDirection, Zone
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.swings import AtrSeries, atr_lookup


@dataclass(slots=True)
class _Span:
    start: int
    end: int
    high: float
    low: float
    limit: float  # the allowed height when the span was found


def detect_balance_zones(
    bars: Sequence[Bar], params: AnalysisPrefs | None = None, atr: AtrSeries | None = None
) -> list[Zone]:
    """Balance zones of ``bars``, oldest first.

    ``atr`` is aligned with ``bars``. Raises ValueError in "atr" mode
    without any ATR value, or when ``atr`` does not match ``bars``.
    """
    prefs = params or AnalysisPrefs()
    n = len(bars)
    if atr and len(atr) != n:
        raise ValueError("atr must have one value per bar")
    if n < prefs.balance_min_bars:
        return []
    atr_at = atr_lookup(atr, n)
    if prefs.balance_mode == "atr" and all(v is None for v in atr_at):
        raise ValueError("balance ATR mode needs ATR values")

    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    closes = [float(b["close"]) for b in bars]

    def allowed_height(i: int) -> float:
        if prefs.balance_mode == "percent":
            return abs(closes[i]) * prefs.balance_max_range_pct / 100
        return prefs.balance_max_height_atr * (atr_at[i] or 0.0)

    spans = _candidates(highs, lows, prefs.balance_min_bars, allowed_height)
    spans = _merge(spans, prefs) if prefs.balance_merge else _drop_overlaps(spans)

    zones: list[Zone] = []
    for span in spans:
        ref_atr = _mean_atr(atr_at, span.start, span.end)
        if prefs.balance_mode == "atr" and ref_atr is not None:
            tolerance = prefs.balance_touch_tolerance_atr * ref_atr
        else:
            mid = (span.high + span.low) / 2
            tolerance = abs(mid) * prefs.balance_touch_tolerance_pct / 100
        touches_high = _visits(
            [highs[k] >= span.high - tolerance for k in range(span.start, span.end + 1)]
        )
        touches_low = _visits(
            [lows[k] <= span.low + tolerance for k in range(span.start, span.end + 1)]
        )
        if min(touches_high, touches_low) < prefs.balance_min_touches:
            continue
        buffer = prefs.balance_break_buffer_atr * (ref_atr or 0.0)
        broken, broken_index = _breakout(closes, span, buffer)
        zones.append(
            Zone(
                start_time=int(bars[span.start]["time"]),
                end_time=int(bars[span.end]["time"]),
                high=span.high,
                low=span.low,
                touches_high=touches_high,
                touches_low=touches_low,
                bars=span.end - span.start + 1,
                start_index=span.start,
                end_index=span.end,
                broken=broken,
                broken_time=None if broken_index is None else int(bars[broken_index]["time"]),
            )
        )
    return zones[-prefs.balance_max_zones :]


def _candidates(
    highs: Sequence[float],
    lows: Sequence[float],
    min_bars: int,
    allowed_height: Callable[[int], float],
) -> list[_Span]:
    n = len(highs)
    spans: list[_Span] = []
    last_end = -1
    for i in range(n):
        limit = float(allowed_height(i))
        if limit <= 0:
            continue
        high, low, j = highs[i], lows[i], i
        if high - low > limit:
            continue
        while j + 1 < n:
            new_high = max(high, highs[j + 1])
            new_low = min(low, lows[j + 1])
            if new_high - new_low > limit:
                break
            high, low, j = new_high, new_low, j + 1
        if j - i + 1 >= min_bars and j > last_end:
            spans.append(_Span(i, j, high, low, limit))
            last_end = j
        if j == n - 1:
            break  # every later start also runs to the end: nothing new
    return spans


def _merge(spans: Sequence[_Span], prefs: AnalysisPrefs) -> list[_Span]:
    merged: list[_Span] = []
    for span in spans:
        if merged:
            last = merged[-1]
            close_in_time = span.start <= last.end + prefs.balance_merge_gap_bars + 1
            overlap_in_price = span.low <= last.high and span.high >= last.low
            high, low = max(last.high, span.high), min(last.low, span.low)
            limit = max(last.limit, span.limit)
            fits = high - low <= limit * prefs.balance_merge_max_height_factor
            if close_in_time and overlap_in_price and fits:
                merged[-1] = _Span(last.start, max(last.end, span.end), high, low, limit)
                continue
        merged.append(_Span(span.start, span.end, span.high, span.low, span.limit))
    return merged


def _drop_overlaps(spans: Sequence[_Span]) -> list[_Span]:
    kept: list[_Span] = []
    for span in spans:
        if kept and span.start <= kept[-1].end:
            continue
        kept.append(span)
    return kept


def _mean_atr(atr_at: Sequence[float | None], start: int, end: int) -> float | None:
    values = [v for v in atr_at[start : end + 1] if v is not None]
    return sum(values) / len(values) if values else None


def _visits(touching: Sequence[bool]) -> int:
    """Separate visits: a run of consecutive touching bars counts once."""
    count = 0
    previous = False
    for flag in touching:
        if flag and not previous:
            count += 1
        previous = flag
    return count


def _breakout(
    closes: Sequence[float], span: _Span, buffer: float
) -> tuple[BreakDirection | None, int | None]:
    for k in range(span.end + 1, len(closes)):
        if closes[k] > span.high + buffer:
            return "up", k
        if closes[k] < span.low - buffer:
            return "down", k
    return None, None
