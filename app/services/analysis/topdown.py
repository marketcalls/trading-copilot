"""Top-down summary: trend per timeframe of the stack, alignment and conflicts.

The stack is the prefs' ``topdown_stack`` or the saved ``default_tf_stack``
(M / W / D / 1H by default); custom timeframes such as 75m, 2H, 2D or Q are
analysed like any other, because bars come from ``get_bars``. Timeframes
are put in order from the longest to the shortest bar, so "higher" always
means the longer one whatever order the user saved.

Per timeframe the newest ``topdown_bars`` bars are analysed with the same
swing, trend and balance tools as a single-timeframe request. A timeframe
whose bars cannot be loaded is reported with its error and left out of the
alignment, so one missing series does not hide the rest.

Alignment: "aligned_up" when every analysed timeframe is in an uptrend,
"aligned_down" when every one is in a downtrend, otherwise "mixed".
Conflicts compare each pair of adjacent analysed timeframes: "opposite"
for an uptrend next to a downtrend, "pause" when one of them is sideways.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Sequence
from typing import Any, Final

from app.services.analysis.balance import detect_balance_zones
from app.services.analysis.loader import (
    AnalysisDataError,
    AnalysisDeps,
    effective_prefs,
    load_series,
)
from app.services.analysis.models import (
    Alignment,
    Conflict,
    TimeframeView,
    TopDownSummary,
    Zone,
)
from app.services.analysis.prefs import AnalysisPrefs
from app.services.analysis.swings import detect_swings
from app.services.analysis.trend import classify_trend

logger = logging.getLogger(__name__)

_CODE: Final = re.compile(r"^(\d*)([smhHDWMQY])$")
# Approximate seconds per unit, for ordering only (a trading day, not 24 h,
# would not change the order).
_UNIT_SECONDS: Final[dict[str, int]] = {
    "s": 1,
    "m": 60,
    "h": 3_600,
    "H": 3_600,
    "D": 86_400,
    "W": 7 * 86_400,
    "M": 30 * 86_400,
    "Q": 91 * 86_400,
    "Y": 365 * 86_400,
}
_STATE_WORDS: Final[dict[str, str]] = {
    "uptrend": "an uptrend",
    "downtrend": "a downtrend",
    "sideways": "a sideways range",
}


def timeframe_seconds(code: str) -> int:
    """Approximate bar length of a timeframe code (broker or custom). Raises ValueError."""
    match = _CODE.match(code.strip())
    if match is None:
        raise ValueError(f"unrecognised timeframe code: {code!r}")
    # Calendar letters stand alone ("D", "M"); intraday units need a number.
    if not match.group(1) and match.group(2) in "smhH":
        raise ValueError(f"unrecognised timeframe code: {code!r}")
    multiplier = int(match.group(1) or 1)
    if multiplier <= 0:
        raise ValueError(f"unrecognised timeframe code: {code!r}")
    return multiplier * _UNIT_SECONDS[match.group(2)]


def order_timeframes(codes: Sequence[str]) -> list[str]:
    """Codes from the longest bar to the shortest; duplicates dropped; stable on ties."""
    unique = list(dict.fromkeys(c.strip() for c in codes if c and c.strip()))
    return sorted(unique, key=timeframe_seconds, reverse=True)


def align(views: Sequence[TimeframeView]) -> tuple[Alignment, list[Conflict]]:
    """Alignment and conflicts of views already ordered from higher to lower."""
    analysed = [v for v in views if v.state is not None]
    states = {v.state for v in analysed}
    alignment: Alignment = "mixed"
    if analysed and states == {"uptrend"}:
        alignment = "aligned_up"
    elif analysed and states == {"downtrend"}:
        alignment = "aligned_down"

    conflicts: list[Conflict] = []
    for higher, lower in itertools.pairwise(analysed):
        if higher.state is None or lower.state is None or higher.state == lower.state:
            continue
        kind = "opposite" if {higher.state, lower.state} == {"uptrend", "downtrend"} else "pause"
        conflicts.append(
            Conflict(
                higher=higher.timeframe,
                lower=lower.timeframe,
                higher_state=higher.state,
                lower_state=lower.state,
                kind=kind,
                text=(
                    f"{higher.timeframe} is in {_STATE_WORDS[higher.state]} while "
                    f"{lower.timeframe} is in {_STATE_WORDS[lower.state]}"
                ),
            )
        )
    return alignment, conflicts


def _active_zone(zones: Sequence[Zone]) -> Zone | None:
    """The newest zone price has not broken out of yet."""
    return next((z for z in reversed(zones) if z.broken is None), None)


async def analyse_timeframe(
    db: Any,
    deps: AnalysisDeps,
    symbol: str,
    exchange: str,
    timeframe: str,
    prefs: AnalysisPrefs,
    *,
    request_id: str | None = None,
) -> TimeframeView:
    """Trend view of one timeframe, or a view carrying the error that stopped it."""
    # Imported lazily: these pull in the cache and indicator modules, which
    # the pure functions above (and their tests) do not need.
    from app.adapters.openalgo.errors import GatewayError
    from app.services.indicator_params import IndicatorError
    from app.services.ohlcv_service import BarsRequestError

    try:
        series = await load_series(
            db,
            deps,
            symbol,
            exchange,
            timeframe,
            prefs,
            bars=prefs.topdown_bars,
            request_id=request_id,
        )
    except AnalysisDataError as exc:
        return TimeframeView(timeframe=timeframe, state=None, error=exc.to_dict())
    except BarsRequestError as exc:
        return TimeframeView(
            timeframe=timeframe,
            state=None,
            error={"error_type": "invalid_request", "message": str(exc)},
        )
    except (GatewayError, IndicatorError) as exc:
        error_type = getattr(exc, "error_type", "error")
        return TimeframeView(
            timeframe=timeframe, state=None, error={"error_type": error_type, "message": str(exc)}
        )

    used = effective_prefs(prefs, series)
    atr = series.atr if series.has_atr else None
    swings = detect_swings(series.bars, None, used, atr=atr)
    trend = classify_trend(series.bars, swings, used, adx=series.adx)
    zones = detect_balance_zones(series.bars, used, atr=atr)
    return TimeframeView(
        timeframe=series.timeframe,
        state=trend.state,
        strength=trend.strength,
        adx=trend.adx,
        last_close=trend.last_close,
        last_time=series.bars[-1]["time"],
        bars=len(series.bars),
        intraday=series.intraday,
        last_swings=trend.last_swings,
        active_zone=_active_zone(zones),
        evidence=trend.evidence,
    )


async def top_down_summary(
    symbol: str,
    exchange: str,
    timeframes: Sequence[str],
    db: Any,
    *,
    deps: AnalysisDeps,
    prefs: AnalysisPrefs | None = None,
    request_id: str | None = None,
) -> TopDownSummary:
    """Analyse every timeframe of the stack (longest first) and compare them."""
    used = prefs or AnalysisPrefs()
    ordered = order_timeframes(timeframes)
    if not ordered:
        raise ValueError("the top-down stack is empty")
    views: list[TimeframeView] = []
    # One after the other, not gathered: they share one DB session, and the
    # rate limiter would serialise the OpenAlgo calls anyway.
    for code in ordered:
        views.append(
            await analyse_timeframe(db, deps, symbol, exchange, code, used, request_id=request_id)
        )
    alignment, conflicts = align(views)
    return TopDownSummary(
        symbol=symbol.strip().upper(),
        exchange=exchange.strip().upper(),
        per_timeframe=tuple(views),
        alignment=alignment,
        conflicts=tuple(conflicts),
    )
