"""Run the structural tools on the final bars of a series, never the forming one.

Every caller (the facades in service.py and the top-down summary) goes
through here so the forming-bar rule lives in one place: swings and zones
are built from ``Series.confirmed_bars``; the trend reads the full series
for its last close and marks what rests on a forming close as provisional;
a zone the forming bar is outside of gets ``provisional_break`` instead of
``broken``.
"""

from __future__ import annotations

from app.services.analysis.balance import detect_balance_zones, mark_provisional_breaks
from app.services.analysis.loader import Series
from app.services.analysis.models import Swing, TrendResult, Zone
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.swings import detect_swings
from app.services.analysis.trend import classify_trend


def confirmed_swings(series: Series, prefs: AnalysisPrefs) -> list[Swing]:
    """Labelled swings of the final bars (indices match ``series.bars``)."""
    return detect_swings(series.confirmed_bars, None, prefs, atr=series.confirmed_atr)


def confirmed_zones(series: Series, prefs: AnalysisPrefs) -> list[Zone]:
    """Balance zones of the final bars, with a provisional break from the forming bar."""
    zones = detect_balance_zones(series.confirmed_bars, prefs, atr=series.confirmed_atr)
    if series.forming and zones:
        buffer = prefs.balance_break_buffer_atr * (series.last_atr or 0.0)
        zones = mark_provisional_breaks(zones, float(series.bars[-1]["close"]), buffer)
    return zones


def trend_of(series: Series, swings: list[Swing], prefs: AnalysisPrefs) -> TrendResult:
    """Trend from confirmed swings and the latest (maybe provisional) close."""
    return classify_trend(series.bars, swings, prefs, adx=series.adx, forming=series.forming)
