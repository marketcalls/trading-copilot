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
   ``balance_merge_max_height_factor`` times the allowed height. The bars
   in the gap between two merged candidates are part of the zone, so their
   highs and lows (closes with ``balance_edge_source`` "close") count for
   its edges and its height too: a zone never hides a close outside its
   own range. Without ``balance_merge`` overlapping candidates are dropped
   instead, oldest kept.
3. Touches. A touch of the top is a visit of the highs to within the touch
   tolerance of the zone high (``balance_touch_tolerance_atr`` times the
   zone's average ATR, or ``balance_touch_tolerance_pct`` percent of its
   mid). Touches have hysteresis: after a touch, the next one only counts
   once price has traded away from that edge by the reset distance
   (``balance_touch_reset_atr`` times the ATR, or
   ``balance_touch_reset_pct`` percent of the mid, never more than half
   the zone height) on a later bar. So bars that hug the edge are one
   visit however they wiggle, and wide bars that swing from edge to edge
   count as repeated visits instead of one long one. The bar that re-arms
   an edge is not also counted as a touch of it: with only OHLC the order
   inside the bar is unknown. Bottom touches mirror it. A zone needs
   ``balance_min_touches`` visits on each side (the facades apply
   ``balance_min_touches_by_tf`` for the series' timeframe first).
   With ``balance_touch_source`` "close" a touch is instead every bar whose
   close lies within the tolerance of the edge, on either side of it (one
   value per bar, so no hysteresis is needed), as a trader counts weekly
   closes at a level. A close beyond the edge by more than the tolerance is
   not a touch.
   With ``balance_min_height_tol`` above 0 a zone shorter than that many
   tolerances is dropped (near 2 tolerances every bar touches an edge).
4. Breakout. The first close after the zone beyond its high (low) plus
   ``balance_break_buffer_atr`` times its ATR marks it broken "up" ("down").

The newest ``balance_max_zones`` zones are returned, oldest first.

``balance_edge_source`` chooses what steps 1 to 3 measure: the highs and
lows ("wick", the default) or the closes ("close"): then the zone's top is
its highest close and its bottom its lowest close, and its height is the
range of closes.

Bars before the ATR warm-up use the percent settings (see
swings.atr_lookup: no ATR value is taken from a later bar).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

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
        value = atr_at[i]
        if prefs.balance_mode == "percent" or value is None:
            # Percent mode, or a bar before the ATR warm-up (no look-ahead).
            return abs(closes[i]) * prefs.balance_max_range_pct / 100
        return prefs.balance_max_height_atr * value

    by_close = prefs.balance_edge_source == "close"
    edge_highs = closes if by_close else highs
    edge_lows = closes if by_close else lows
    spans = _candidates(edge_highs, edge_lows, prefs.balance_min_bars, allowed_height)
    spans = (
        _merge(spans, prefs, edge_highs, edge_lows)
        if prefs.balance_merge
        else _drop_overlaps(spans)
    )

    zones: list[Zone] = []
    for span in spans:
        ref_atr = _mean_atr(atr_at, span.start, span.end)
        mid = (span.high + span.low) / 2
        if prefs.balance_mode == "atr" and ref_atr is not None:
            tolerance = prefs.balance_touch_tolerance_atr * ref_atr
            reset = prefs.balance_touch_reset_atr * ref_atr
        else:
            tolerance = abs(mid) * prefs.balance_touch_tolerance_pct / 100
            reset = abs(mid) * prefs.balance_touch_reset_pct / 100
        # Away from the edge by at least the tolerance (or it would re-arm
        # inside the touch band), but never past the mid: a zone must be
        # able to re-arm from within itself.
        reset = min(max(reset, tolerance), (span.high - span.low) / 2)
        touches_high, touches_low = edge_touches(
            highs[span.start : span.end + 1],
            lows[span.start : span.end + 1],
            closes[span.start : span.end + 1],
            span.high,
            span.low,
            tolerance,
            reset,
            prefs.balance_touch_source,
        )
        if min(touches_high, touches_low) < prefs.balance_min_touches:
            continue
        if (
            prefs.balance_min_height_tol > 0
            and span.high - span.low < prefs.balance_min_height_tol * tolerance
        ):
            continue
        buffer = prefs.balance_break_buffer_atr * (ref_atr or 0.0)
        broken, broken_index = _breakout(closes, span, buffer)
        inside = closes[span.start : span.end + 1]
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
                touch_tolerance=tolerance,
                close_high=max(inside),
                close_low=min(inside),
                closes_above_high=sum(1 for c in inside if c > span.high),
                closes_below_low=sum(1 for c in inside if c < span.low),
            )
        )
    return zones[-prefs.balance_max_zones :]


def zone_rule_check(
    bars: Sequence[Bar],
    params: AnalysisPrefs,
    atr: AtrSeries | None,
    start_time: int,
    end_time: int,
    high: float,
    low: float,
) -> dict[str, object]:
    """Whether the zone rule of ``params`` accepts a given zone (high, low, time span).

    The detector's own rule applied to a drawing instead of a candidate: the
    bars from ``start_time`` to ``end_time`` (clipped to ``bars``), the edge
    values chosen by ``balance_edge_source`` all inside the zone (within the
    touch tolerance), at least ``balance_min_bars`` bars, and at least
    ``balance_min_touches`` touches of each edge counted as
    :func:`detect_balance_zones` counts them. Skill replay uses it to judge
    a rule against the user's own final zones, so a looser rule that would
    accept a zone the user rejected is caught even when the detector did
    not draw that exact zone. ``endorsed`` is the verdict; the other keys
    say why.
    """
    prefs = params
    n = len(bars)
    rows = [k for k in range(n) if start_time <= int(bars[k]["time"]) <= end_time]
    if not rows or high < low:
        return {"endorsed": False, "bars": 0, "reason": "no bars inside the zone"}
    first, last = rows[0], rows[-1]
    atr_at = atr_lookup(atr, n) if atr is None or len(atr) == n else [None] * n
    ref_atr = _mean_atr(atr_at, first, last)
    mid = (high + low) / 2
    if prefs.balance_mode == "atr" and ref_atr is not None:
        tolerance = prefs.balance_touch_tolerance_atr * ref_atr
        reset = prefs.balance_touch_reset_atr * ref_atr
    else:
        tolerance = abs(mid) * prefs.balance_touch_tolerance_pct / 100
        reset = abs(mid) * prefs.balance_touch_reset_pct / 100
    reset = min(max(reset, tolerance), (high - low) / 2)
    highs = [float(bars[k]["high"]) for k in range(first, last + 1)]
    lows = [float(bars[k]["low"]) for k in range(first, last + 1)]
    closes = [float(bars[k]["close"]) for k in range(first, last + 1)]
    by_close = prefs.balance_edge_source == "close"
    top = max(closes if by_close else highs)
    bottom = min(closes if by_close else lows)
    contained = top <= high + tolerance and bottom >= low - tolerance
    touches_high, touches_low = edge_touches(
        highs, lows, closes, high, low, tolerance, reset, prefs.balance_touch_source
    )
    count = last - first + 1
    reasons = []
    if not contained:
        reasons.append("a bar inside it goes beyond an edge")
    if count < prefs.balance_min_bars:
        reasons.append(f"{count} bars, fewer than {prefs.balance_min_bars}")
    if min(touches_high, touches_low) < prefs.balance_min_touches:
        reasons.append(
            f"touches {touches_high}/{touches_low}, fewer than {prefs.balance_min_touches}"
        )
    return {
        "endorsed": not reasons,
        "bars": count,
        "touches_high": touches_high,
        "touches_low": touches_low,
        "min_touches": prefs.balance_min_touches,
        "contained": contained,
        "tolerance": round(tolerance, 6),
        "reason": "; ".join(reasons) or "the rule accepts it",
    }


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


def edge_touches(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    high: float,
    low: float,
    tolerance: float,
    reset: float,
    source: str,
) -> tuple[int, int]:
    """(touches of ``high``, touches of ``low``) by the bars given (one zone's bars).

    ``source`` "close": every close within ``tolerance`` of the edge, on
    either side. Otherwise visits of the highs (lows) with hysteresis, as
    described in the module docstring.
    """
    if source == "close":
        return (
            sum(1 for c in closes if abs(c - high) <= tolerance),
            sum(1 for c in closes if abs(c - low) <= tolerance),
        )
    return (
        _visits([h >= high - tolerance for h in highs], [lo <= high - reset for lo in lows]),
        _visits([lo <= low + tolerance for lo in lows], [h >= low + reset for h in highs]),
    )


def _merge(
    spans: Sequence[_Span],
    prefs: AnalysisPrefs,
    edge_highs: Sequence[float],
    edge_lows: Sequence[float],
) -> list[_Span]:
    """Join spans close in time and price; the bars between two joined spans are in the zone."""
    merged: list[_Span] = []
    for span in spans:
        if merged:
            last = merged[-1]
            close_in_time = span.start <= last.end + prefs.balance_merge_gap_bars + 1
            overlap_in_price = span.low <= last.high and span.high >= last.low
            high, low = max(last.high, span.high), min(last.low, span.low)
            # The gap bars (if any) are inside the merged zone: fold them in.
            gap = range(last.end + 1, span.start)
            if gap:
                high = max(high, *(edge_highs[k] for k in gap))
                low = min(low, *(edge_lows[k] for k in gap))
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


def _visits(touching: Sequence[bool], away: Sequence[bool]) -> int:
    """Separate visits of one edge, with hysteresis.

    ``touching[k]``: bar k reached the edge (within the tolerance).
    ``away[k]``: bar k traded at least the reset distance away from it.
    A touch counts only while the edge is armed; it then disarms, and only
    a later bar that trades away re-arms it. A re-arming bar is not also a
    touch: which of its extremes came first is unknown.
    """
    count = 0
    armed = True
    for touch, gone in zip(touching, away, strict=True):
        if armed:
            if touch:
                count += 1
                armed = False
        elif gone:
            armed = True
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


def mark_provisional_breaks(
    zones: Sequence[Zone], forming_close: float, buffer: float = 0.0
) -> list[Zone]:
    """Flag unbroken zones whose forming bar closes beyond them, as provisional.

    The forming bar is never used to decide ``broken`` (it can close back
    inside); this only tells the reader that price is outside right now.
    """
    flagged: list[Zone] = []
    for zone in zones:
        direction: BreakDirection | None = None
        if zone.broken is None:
            if forming_close > zone.high + buffer:
                direction = "up"
            elif forming_close < zone.low - buffer:
                direction = "down"
        flagged.append(replace(zone, provisional_break=direction) if direction else zone)
    return flagged
