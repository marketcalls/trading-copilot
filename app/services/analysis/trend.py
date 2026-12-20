"""Trend state from swing structure, strength from ADX.

The state is read from the last swing high and the last swing low only,
which is the classic Dow reading and easy to check on the chart:

- uptrend: the last high is a higher high (HH) and the last low a higher
  low (HL);
- downtrend: the last high is a lower high (LH) and the last low a lower
  low (LL);
- sideways: anything else, including equal highs or lows, a broadening
  (HH with LL) or narrowing (LH with HL) structure, or fewer than two swings
  of each kind.

With ``trend_break_check`` a close beyond the last opposing swing cancels
the structure (an uptrend whose close is below its last higher low is not
an uptrend any more, even before a new swing confirms it), and the state
becomes sideways with that break as evidence.

When the newest bar is still forming (``forming=True``), the swings were
built from the final bars only (see loader.Series.confirmed_bars), but the
last close is the forming bar's: anything that rests on it, the break
check included, is marked ``provisional`` and a ``forming_bar`` evidence
item says so, because that close can still change before the bar ends.

ADX never changes the state; it only grades how strong it is (weak below
``adx_trend_threshold``, strong from ``adx_strong_threshold``) and adds
evidence when the directional indicators disagree with the structure. That
keeps the state checkable against the swings drawn on the chart.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from app.services.analysis.models import (
    Bar,
    Evidence,
    Strength,
    Swing,
    TrendResult,
    TrendState,
    clean_number,
    clean_price,
)
from app.services.analysis.prefs import AnalysisPrefs

# How many of the newest swings a trend result carries for the agent to cite.
LAST_SWINGS = 4


def _fmt(price: float) -> str:
    return f"{price:.2f}" if abs(price) >= 1 else f"{price:.4f}"


def _swing_evidence(swing: Swing, prior: Swing) -> Evidence:
    values = {
        "price": clean_price(swing.price),
        "time": swing.time,
        "previous_price": clean_price(prior.price),
        "previous_time": prior.time,
    }
    kind = "high" if swing.kind == "high" else "low"
    if swing.equal:
        return Evidence(
            f"equal_{kind}s",
            f"Equal swing {kind}s near {_fmt(swing.price)} and {_fmt(prior.price)}",
            values,
        )
    relation = "above" if swing.price > prior.price else "below"
    return Evidence(
        {"HH": "higher_high", "LH": "lower_high", "HL": "higher_low", "LL": "lower_low"}[
            str(swing.label)
        ],
        f"Last swing {kind} {_fmt(swing.price)} ({swing.label}) is {relation} "
        f"the previous swing {kind} {_fmt(prior.price)}",
        values,
    )


def grade_strength(adx: float | None, prefs: AnalysisPrefs) -> Strength:
    if adx is None:
        return "unknown"
    if adx >= prefs.adx_strong_threshold:
        return "strong"
    if adx >= prefs.adx_trend_threshold:
        return "moderate"
    return "weak"


def classify_trend(
    bars: Sequence[Bar],
    swings: Sequence[Swing],
    params: AnalysisPrefs | None = None,
    adx: Mapping[str, float | None] | None = None,
    *,
    forming: bool = False,
) -> TrendResult:
    """Trend state, strength and evidence. ``adx`` holds the latest adx, plus_di, minus_di.

    ``forming`` says the last bar of ``bars`` is still forming: its close is
    then used, but every conclusion drawn from it is marked provisional.
    """
    prefs = params or AnalysisPrefs()
    provisional = bool(forming and bars)
    reading = dict(adx or {})
    adx_value = clean_number(reading.get("adx"), 4)
    plus_di = clean_number(reading.get("plus_di"), 4)
    minus_di = clean_number(reading.get("minus_di"), 4)
    last_close = float(bars[-1]["close"]) if bars else None

    highs = [s for s in swings if s.kind == "high"]
    lows = [s for s in swings if s.kind == "low"]
    evidence: list[Evidence] = []
    state: TrendState = "sideways"
    if provisional and last_close is not None:
        evidence.append(
            Evidence(
                "forming_bar",
                f"The newest bar is still forming: its close {_fmt(last_close)} is provisional "
                "and swings use the final bars only",
                {
                    "provisional": True,
                    "close": clean_price(last_close),
                    "time": int(bars[-1]["time"]),
                },
            )
        )

    if len(highs) < 2 or len(lows) < 2:
        evidence.append(
            Evidence(
                "insufficient_swings",
                f"Only {len(highs)} swing highs and {len(lows)} swing lows: "
                "not enough structure to call a trend",
                {"highs": len(highs), "lows": len(lows)},
            )
        )
    else:
        last_high, last_low = highs[-1], lows[-1]
        evidence.append(_swing_evidence(last_high, highs[-2]))
        evidence.append(_swing_evidence(last_low, lows[-2]))
        labels = (last_high.label, last_low.label)
        if labels == ("HH", "HL"):
            state = "uptrend"
        elif labels == ("LH", "LL"):
            state = "downtrend"
        elif labels == ("HH", "LL"):
            evidence.append(
                Evidence("broadening", "Higher high with a lower low: a broadening range")
            )
        elif labels == ("LH", "HL"):
            evidence.append(
                Evidence("narrowing", "Lower high with a higher low: a narrowing range")
            )

        if prefs.trend_break_check and last_close is not None:
            if state == "uptrend" and last_close < last_low.price:
                state = "sideways"
                evidence.append(
                    Evidence(
                        "structure_break_down",
                        f"Close {_fmt(last_close)} is below the last higher low "
                        f"{_fmt(last_low.price)}: the uptrend structure is broken"
                        + (" (provisional: the bar is still forming)" if provisional else ""),
                        {
                            "close": clean_price(last_close),
                            "level": clean_price(last_low.price),
                            "provisional": provisional,
                        },
                    )
                )
            elif state == "downtrend" and last_close > last_high.price:
                state = "sideways"
                evidence.append(
                    Evidence(
                        "structure_break_up",
                        f"Close {_fmt(last_close)} is above the last lower high "
                        f"{_fmt(last_high.price)}: the downtrend structure is broken"
                        + (" (provisional: the bar is still forming)" if provisional else ""),
                        {
                            "close": clean_price(last_close),
                            "level": clean_price(last_high.price),
                            "provisional": provisional,
                        },
                    )
                )

    strength = grade_strength(adx_value, prefs)
    if adx_value is not None:
        evidence.append(
            Evidence(
                "adx",
                f"ADX({prefs.adx_period}) {adx_value:.1f}: {strength} trend strength",
                {
                    "adx": clean_number(adx_value, 2),
                    "plus_di": clean_number(plus_di, 2),
                    "minus_di": clean_number(minus_di, 2),
                },
            )
        )
        if plus_di is not None and minus_di is not None:
            if state == "uptrend" and minus_di > plus_di:
                evidence.append(
                    Evidence("di_disagrees", "-DI is above +DI although the swings rise")
                )
            elif state == "downtrend" and plus_di > minus_di:
                evidence.append(
                    Evidence("di_disagrees", "+DI is above -DI although the swings fall")
                )
        if state == "sideways" and adx_value >= prefs.adx_trend_threshold:
            evidence.append(
                Evidence(
                    "adx_without_structure",
                    "ADX shows a directional move that the swing structure does not confirm",
                )
            )

    return TrendResult(
        state=state,
        strength=strength,
        evidence=tuple(evidence),
        last_swings=tuple(swings[-LAST_SWINGS:]),
        adx=adx_value,
        plus_di=plus_di,
        minus_di=minus_di,
        last_close=last_close,
        last_close_provisional=provisional,
    )
