"""Swing detection and HH / HL / LH / LL labelling.

Two methods, chosen by ``AnalysisPrefs.swing_method``:

- ``pivot`` (fractal): bar i is a swing high when its high is strictly above
  the highs of the ``pivot_left`` bars before it and at least as high as the
  ``pivot_right`` bars after it (lows mirrored). The asymmetry makes a flat
  top of equal bars yield one pivot (the first), not none and not several.
  The newest ``pivot_right`` bars cannot be pivots yet: they are not
  confirmed. With ``pivot_alternate`` two highs in a row (no low pivot
  between them) keep only the higher one (the earlier one on a tie), so
  highs and lows alternate as a swing sequence should.
- ``zigzag``: a swing is confirmed when price reverses from the running
  extreme by a threshold, either ``zigzag_pct`` percent of the extreme or
  ``zigzag_atr_mult`` times the ATR at the reversal bar. A bar that makes a
  new extreme never also confirms a reversal: with only OHLC we cannot know
  which came first, so the conservative reading is taken. The running
  extreme at the end is not a swing: it is not confirmed yet. When a
  reversal confirms at bar i, the new running extreme is the most extreme
  bar since the swing just confirmed (earliest on a tie), not bar i: with
  an ATR threshold that changes per bar, a deeper bar before i may not
  have confirmed on its own, and it is still the real turning point.
  The first bar of the window has no left context, so it is never
  reported as a zigzag swing (pivot mode already skips the first
  ``pivot_left`` bars): otherwise where the window was cut, not market
  structure, would decide the first label.

Labels compare each swing with the reference swing of the same kind: HH or
LH for highs, HL or LL for lows. When the two prices are within the equal
tolerance (``equal_tolerance_atr`` times ATR at the swing, or
``equal_tolerance_pct`` percent of price without ATR) the swing is marked
``equal`` (equal highs or equal lows) and gets no label. The reference is
the last swing of that kind that was not equal (or the first one), so a
run of small steps that each stay inside the tolerance is still labelled
HH, HL, LH or LL once the steps add up to more than the tolerance. The
first swing of each kind has no label.

ATR values before the indicator's warm-up are not back-filled from later
bars (that would use volatility from the future): those bars use the
percent settings instead. Later gaps carry the last known ATR forward.

All arithmetic is deterministic; the same bars and prefs always give the
same swings.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from app.services.analysis.models import Bar, Swing, SwingKind, SwingLabel
from app.services.analysis.prefs import AnalysisPrefs

AtrSeries = Sequence[float | None]

# Bars at the start of the window that cannot be a zigzag swing: the first
# bar has nothing to its left to be a turning point against.
ZIGZAG_EDGE_BARS = 1


def detect_swings(
    bars: Sequence[Bar],
    method: str | None = None,
    params: AnalysisPrefs | None = None,
    *,
    atr: AtrSeries | None = None,
) -> list[Swing]:
    """Labelled swings of ``bars`` (oldest first), by ``method`` or the prefs' method.

    ``atr`` is the ATR aligned with ``bars`` (None where not yet defined);
    the zigzag ATR mode needs it, and it sharpens the equal tolerance.
    Raises ValueError for an unknown method or ATR mode without ATR values.
    """
    prefs = params or AnalysisPrefs()
    chosen = method or prefs.swing_method
    if len(atr or ()) not in (0, len(bars)):
        raise ValueError("atr must have one value per bar")
    if chosen == "pivot":
        raw = find_pivots(bars, prefs.pivot_left, prefs.pivot_right)
        if prefs.pivot_alternate:
            raw = alternate(raw)
    elif chosen == "zigzag":
        raw = zigzag(bars, prefs, atr=atr)
    else:
        raise ValueError(f"unknown swing method: {chosen!r} (use 'pivot' or 'zigzag')")
    return label_swings(raw, prefs, atr=atr)


def find_pivots(bars: Sequence[Bar], left: int, right: int) -> list[Swing]:
    """Fractal pivots, oldest first, unlabelled. A bar may be both a high and a low."""
    if left < 1 or right < 1:
        raise ValueError("pivot strength must be at least 1 on each side")
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    pivots: list[Swing] = []
    for i in range(left, len(bars) - right):
        high, low = highs[i], lows[i]
        if all(high > h for h in highs[i - left : i]) and all(
            high >= h for h in highs[i + 1 : i + 1 + right]
        ):
            pivots.append(Swing(int(bars[i]["time"]), high, "high", i))
        if all(low < v for v in lows[i - left : i]) and all(
            low <= v for v in lows[i + 1 : i + 1 + right]
        ):
            pivots.append(Swing(int(bars[i]["time"]), low, "low", i))
    return pivots


def alternate(pivots: Sequence[Swing]) -> list[Swing]:
    """Collapse runs of one kind to their extreme so highs and lows alternate."""
    # An outside bar can be both a high and a low pivot. Put the one that
    # continues the alternation first, so it is not swallowed by the run.
    ordered: list[Swing] = []
    i = 0
    while i < len(pivots):
        same_bar = [p for p in pivots[i:] if p.index == pivots[i].index]
        if len(same_bar) == 2 and ordered and ordered[-1].kind == same_bar[0].kind:
            same_bar.reverse()
        ordered.extend(same_bar)
        i += len(same_bar)

    result: list[Swing] = []
    for pivot in ordered:
        if result and result[-1].kind == pivot.kind:
            previous = result[-1]
            more_extreme = (
                pivot.price > previous.price
                if pivot.kind == "high"
                else pivot.price < previous.price
            )
            if more_extreme:
                result[-1] = pivot
            continue
        result.append(pivot)
    return result


def atr_lookup(atr: AtrSeries | None, length: int) -> list[float | None]:
    """ATR per bar, later gaps forward-filled; leading gaps stay None.

    Leading bars are never back-filled with a later value: that value was
    not known at the time (look-ahead), so callers fall back to their
    percent settings for those bars.
    """
    if not atr:
        return [None] * length
    values: list[float | None] = [
        float(v) if v is not None and math.isfinite(float(v)) and float(v) > 0 else None
        for v in atr
    ]
    filled: list[float | None] = []
    last: float | None = None
    for value in values:
        if value is not None:
            last = value
        filled.append(last)
    return filled


def zigzag(
    bars: Sequence[Bar], prefs: AnalysisPrefs, *, atr: AtrSeries | None = None
) -> list[Swing]:
    """Confirmed zigzag swings, oldest first, unlabelled (they always alternate)."""
    n = len(bars)
    if n == 0:
        return []
    atr_at = atr_lookup(atr, n)
    if prefs.zigzag_mode == "atr" and all(v is None for v in atr_at):
        raise ValueError("zigzag ATR mode needs ATR values")

    def threshold(i: int, price: float) -> float:
        value = atr_at[i]
        if prefs.zigzag_mode == "percent" or value is None:
            # Percent mode, or a bar before the ATR warm-up (no look-ahead).
            return abs(price) * prefs.zigzag_pct / 100
        return prefs.zigzag_atr_mult * value

    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    swings: list[Swing] = []

    def confirm(index: int, kind: SwingKind) -> None:
        if index < ZIGZAG_EDGE_BARS:
            return  # no left context: an artifact of where the window starts
        price = highs[index] if kind == "high" else lows[index]
        swings.append(Swing(int(bars[index]["time"]), price, kind, index))

    def lowest(start: int, end: int) -> int:
        """Index of the lowest low in [start, end], the earliest on a tie."""
        return min(range(start, end + 1), key=lambda k: (lows[k], k))

    def highest(start: int, end: int) -> int:
        """Index of the highest high in [start, end], the earliest on a tie."""
        return min(range(start, end + 1), key=lambda k: (-highs[k], k))

    # Until the first reversal the direction is unknown: track both extremes.
    hi, lo = 0, 0
    direction: SwingKind | None = None  # the kind of the running extreme
    ext = 0
    for i in range(1, n):
        if direction is None:
            if highs[i] > highs[hi]:
                hi = i
            if lows[i] < lows[lo]:
                lo = i
            if hi == lo:
                continue
            move = highs[hi] - lows[lo]
            if lo < hi and move >= threshold(i, lows[lo]) > 0:
                confirm(lo, "low")
                direction, ext = "high", hi
            elif hi < lo and move >= threshold(i, highs[hi]) > 0:
                confirm(hi, "high")
                direction, ext = "low", lo
            continue
        if direction == "high":
            if highs[i] > highs[ext]:
                ext = i
            elif highs[ext] - lows[i] >= threshold(i, highs[ext]) > 0:
                confirm(ext, "high")
                direction, ext = "low", lowest(ext + 1, i)
        else:
            if lows[i] < lows[ext]:
                ext = i
            elif highs[i] - lows[ext] >= threshold(i, lows[ext]) > 0:
                confirm(ext, "low")
                direction, ext = "high", highest(ext + 1, i)
    return swings


def equal_tolerance(price: float, atr_value: float | None, prefs: AnalysisPrefs) -> float:
    """How close two swing prices must be to count as equal."""
    if atr_value is not None and atr_value > 0:
        return prefs.equal_tolerance_atr * atr_value
    return abs(price) * prefs.equal_tolerance_pct / 100


def label_swings(
    swings: Sequence[Swing], prefs: AnalysisPrefs, *, atr: AtrSeries | None = None
) -> list[Swing]:
    """The same swings with HH / HL / LH / LL labels and the equal flag set."""
    atr_at = atr_lookup(atr, max((s.index for s in swings), default=-1) + 1)
    # The reference per kind: the last swing that was not equal. Moving it
    # to an equal swing would let small steps creep forever without a label.
    previous: dict[str, Swing] = {}
    labelled: list[Swing] = []
    for swing in swings:
        prior = previous.get(swing.kind)
        label: SwingLabel | None = None
        equal = False
        if prior is not None:
            tolerance = equal_tolerance(swing.price, atr_at[swing.index], prefs)
            diff = swing.price - prior.price
            if abs(diff) <= tolerance:
                equal = True
            elif swing.kind == "high":
                label = "HH" if diff > 0 else "LH"
            else:
                label = "HL" if diff > 0 else "LL"
        labelled.append(
            Swing(swing.time, swing.price, swing.kind, swing.index, label=label, equal=equal)
        )
        if not equal:
            previous[swing.kind] = swing
    return labelled
