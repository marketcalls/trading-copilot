"""Warm-up for anchored indicators (vwap, pivot_points with an anchor).

An anchored value restarts at every anchor period (a session, a week, a
month) and depends on every bar since that start. When the loaded bars begin
inside a period, the SDK computes that first period from the bars it has and
returns values that are finite but wrong: a session VWAP missing its morning,
pivot levels drawn from a truncated previous week. A warm-up expression over
parameters cannot size this, because the bars a period holds depend on the
timeframe and the anchor, so the service asks this module instead:

- :func:`anchored_warmup` gives the bars to load before the window: the bars
  of one anchor period per ``anchor_periods`` (one for vwap, two for
  pivot_points: the levels come from the previous complete period), plus one.
- :func:`first_valid_bar` finds, in the bars actually loaded, the first bar
  whose value is built only from complete periods, using the SDK's own
  period splitter so the boundaries match the computation exactly. The
  service blanks every value before it and reports the warm-up as not
  satisfied when the window starts earlier.

Bars per period are estimated from the session hours, like every other
look-back here; the trimming step is exact, so an estimate that is too short
can only cost values, never return wrong ones.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pandas as pd

from app.adapters.openalgo.indicators import anchor_kind, anchor_starts
from app.services.indicator_params import ResolvedSpec

ANCHOR_PARAM: Final = "anchor"
# Trading sessions per period, for the bar estimate. Crypto counts calendar
# days.
_SESSIONS_PER_WEEK: Final = {False: 5, True: 7}
_SESSIONS_PER_MONTH: Final = {False: 23, True: 31}
_UNIT_SECONDS: Final[dict[str, int]] = {"second": 1, "minute": 60, "hour": 3600}
# Day-or-longer bar sizes in sessions per unit (before the multiplier).
_UNIT_SESSIONS: Final[dict[str, tuple[int, int]]] = {
    # unit: (sessions on exchanges with a Monday to Friday week, on CRYPTO)
    "day": (1, 1),
    "week": (5, 7),
    "month": (23, 31),
    "quarter": (69, 92),
    "year": (276, 365),
}


@dataclass(frozen=True, slots=True)
class BarShape:
    """What one bar of the requested timeframe spans."""

    unit: str  # second, minute, hour, day, week, month, quarter, year
    multiplier: int
    session_minutes: int  # regular session length of the exchange
    always_open: bool = False

    @property
    def intraday(self) -> bool:
        return self.unit in _UNIT_SECONDS

    @property
    def bar_seconds(self) -> int:
        return _UNIT_SECONDS.get(self.unit, 86_400) * max(1, self.multiplier)

    @property
    def bars_per_session(self) -> int:
        return max(1, math.ceil(self.session_minutes * 60 / self.bar_seconds))

    @property
    def sessions_per_bar(self) -> int:
        normal, crypto = _UNIT_SESSIONS.get(self.unit, (1, 1))
        return (crypto if self.always_open else normal) * max(1, self.multiplier)


def anchor_of(resolved: ResolvedSpec) -> str | None:
    """The anchor a resolved anchored indicator uses, None when unanchored."""
    if resolved.spec.anchor_periods <= 0:
        return None
    value = resolved.values.get(ANCHOR_PARAM)
    return value if isinstance(value, str) and value else None


def bars_per_period(anchor: str, shape: BarShape) -> int:
    """Estimated bars of ``shape`` in one ``anchor`` period (at least 1)."""
    kind, size = anchor_kind(anchor)
    if shape.intraday:
        if kind == "seconds":
            # Intraday anchors restart every session (see the SDK's period_ids).
            return min(shape.bars_per_session, max(1, math.ceil(size / shape.bar_seconds)))
        sessions = _sessions(kind, size, shape.always_open)
        return shape.bars_per_session * sessions
    if kind in ("seconds", "day"):
        return 1  # every bar of a day or longer is its own period
    return max(1, math.ceil(_sessions(kind, size, shape.always_open) / shape.sessions_per_bar))


def _sessions(kind: str, size: int, always_open: bool) -> int:
    if kind == "week":
        return _SESSIONS_PER_WEEK[always_open] * size
    if kind == "months":
        return _SESSIONS_PER_MONTH[always_open] * size
    return size if kind == "day" else 1


def anchored_warmup(resolved: ResolvedSpec, shape: BarShape) -> int:
    """Bars of warm-up for ``resolved`` on ``shape``, nested references included.

    Same as ``resolved.warmup`` except that an anchored indicator (at any
    nesting level) needs at least its anchor periods plus one bar.
    """
    own = resolved.own_warmup
    anchor = anchor_of(resolved)
    if anchor is not None:
        own = max(own, bars_per_period(anchor, shape) * resolved.spec.anchor_periods + 1)
    nested = max(
        (
            anchored_warmup(series.spec, shape)
            for series in resolved.series.values()
            if series.spec is not None
        ),
        default=0,
    )
    return own + nested


def first_valid_bar(resolved: ResolvedSpec, index: pd.DatetimeIndex) -> int | None:
    """First bar whose anchored value uses complete periods only; None if unanchored.

    The first loaded bar may sit inside a period, so the first period is never
    trusted: a vwap value is right from the first period start after bar 0,
    pivot levels (built from the previous period) from the second. Returns
    ``len(index)`` when no bar qualifies.
    """
    anchor = anchor_of(resolved)
    if anchor is None:
        return None
    starts = anchor_starts(index, anchor)
    boundaries = np.flatnonzero(starts[1:]) + 1
    need = resolved.spec.anchor_periods
    if len(boundaries) < need:
        return len(index)
    return int(boundaries[need - 1])


def blank_before(outputs: Mapping[str, np.ndarray], first: int) -> dict[str, Any]:
    """Copies of the float ``outputs`` with every value before ``first`` set to NaN."""
    out: dict[str, Any] = {}
    for name, values in outputs.items():
        if values.dtype == bool:
            out[name] = values
            continue
        blanked = values.astype("float64", copy=True)
        blanked[:first] = np.nan
        out[name] = blanked
    return out
