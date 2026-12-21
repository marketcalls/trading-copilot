"""Result types of the deterministic analysis tools, and their JSON form.

Every result is a frozen dataclass with ``to_dict()`` returning plain JSON
types only (str, int, float, bool, None, list, dict): the agent runtime
stores these dicts as tool results and the chat renders tables from them, so
nothing here may hold a numpy scalar, a NaN or a datetime.

Times are UTC epoch seconds (what the chart and the cache use) and every
time also gets an IST label, because the user reads Indian market times.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo

IST: Final = ZoneInfo("Asia/Kolkata")

Bar = Mapping[str, Any]
SwingKind = Literal["high", "low"]
SwingLabel = Literal["HH", "HL", "LH", "LL"]
TrendState = Literal["uptrend", "downtrend", "sideways"]
Strength = Literal["weak", "moderate", "strong", "unknown"]
Alignment = Literal["aligned_up", "aligned_down", "mixed"]
BreakDirection = Literal["up", "down"]

# Decimal places kept in prices: enough for currency pairs (4) and crypto
# fractions, few enough that float noise (1000.0000000002) never shows.
PRICE_DECIMALS: Final = 6


def ist_label(ts: int, *, intraday: bool) -> str:
    """'2026-12-16 09:15 IST' for intraday bars, '2026-12-16' for day or longer."""
    moment = datetime.fromtimestamp(int(ts), tz=UTC).astimezone(IST)
    return moment.strftime("%Y-%m-%d %H:%M IST") if intraday else moment.strftime("%Y-%m-%d")


def clean_price(value: float) -> float:
    return round(float(value), PRICE_DECIMALS)


def clean_number(value: Any, digits: int = 4) -> float | None:
    """A finite rounded float, or None for missing, NaN and infinity."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def is_intraday_bars(bars: Sequence[Bar]) -> bool:
    """True when consecutive bars are less than a day apart (labels then show the time)."""
    if len(bars) < 2:
        return False
    step = min(
        int(bars[i]["time"]) - int(bars[i - 1]["time"]) for i in range(1, min(len(bars), 50))
    )
    return 0 < step < 86_400


@dataclass(frozen=True, slots=True)
class Swing:
    """A confirmed swing point. ``index`` is its position in the analysed bars."""

    time: int
    price: float
    kind: SwingKind
    index: int
    label: SwingLabel | None = None
    # True when the price is within the equal-level tolerance of the previous
    # swing of the same kind (equal highs or equal lows): label is then None,
    # because calling a 0.05 difference "higher" would be noise.
    equal: bool = False

    def to_dict(self, *, intraday: bool) -> dict[str, Any]:
        return {
            "time": self.time,
            "time_ist": ist_label(self.time, intraday=intraday),
            "price": clean_price(self.price),
            "kind": self.kind,
            "label": self.label,
            "equal": self.equal,
            "index": self.index,
        }


@dataclass(frozen=True, slots=True)
class Evidence:
    """One fact behind a classification, in words and numbers."""

    code: str
    text: str
    values: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "text": self.text, **dict(self.values)}


@dataclass(frozen=True, slots=True)
class TrendResult:
    state: TrendState
    strength: Strength
    evidence: tuple[Evidence, ...]
    last_swings: tuple[Swing, ...]
    adx: float | None = None
    plus_di: float | None = None
    minus_di: float | None = None
    last_close: float | None = None
    # The last close is a forming bar's: it can still change.
    last_close_provisional: bool = False

    def to_dict(self, *, intraday: bool) -> dict[str, Any]:
        return {
            "state": self.state,
            "strength": self.strength,
            "adx": clean_number(self.adx, 2),
            "plus_di": clean_number(self.plus_di, 2),
            "minus_di": clean_number(self.minus_di, 2),
            "last_close": None if self.last_close is None else clean_price(self.last_close),
            "last_close_provisional": self.last_close_provisional,
            "evidence": [e.to_dict() for e in self.evidence],
            "last_swings": [s.to_dict(intraday=intraday) for s in self.last_swings],
        }


@dataclass(frozen=True, slots=True)
class Zone:
    """A balance (consolidation) zone: bars that stayed inside a narrow range."""

    start_time: int
    end_time: int
    high: float
    low: float
    touches_high: int
    touches_low: int
    bars: int
    start_index: int
    end_index: int
    broken: BreakDirection | None = None
    broken_time: int | None = None
    # The forming bar's close is beyond the zone. Not a break yet: the bar
    # can still close back inside, so ``broken`` stays None.
    provisional_break: BreakDirection | None = None
    # The touch tolerance the zone was judged with (price units), when known.
    touch_tolerance: float | None = None
    # The highest and lowest close of the bars in the span, and how many
    # closes lie beyond each edge: what an edge check against closes needs,
    # so the Analyst does not fetch the bars again.
    close_high: float | None = None
    close_low: float | None = None
    closes_above_high: int = 0
    closes_below_low: int = 0

    @property
    def mid(self) -> float:
        return (self.high + self.low) / 2

    def to_dict(self, *, intraday: bool) -> dict[str, Any]:
        return {
            "start_time": self.start_time,
            "start_time_ist": ist_label(self.start_time, intraday=intraday),
            "end_time": self.end_time,
            "end_time_ist": ist_label(self.end_time, intraday=intraday),
            "high": clean_price(self.high),
            "low": clean_price(self.low),
            "mid": clean_price(self.mid),
            "height": clean_price(self.high - self.low),
            "touches_high": self.touches_high,
            "touches_low": self.touches_low,
            "bars": self.bars,
            "broken": self.broken,
            "broken_time": self.broken_time,
            "broken_time_ist": (
                None if self.broken_time is None else ist_label(self.broken_time, intraday=intraday)
            ),
            "provisional_break": self.provisional_break,
            "touch_tolerance": (
                None if self.touch_tolerance is None else clean_price(self.touch_tolerance)
            ),
            # Height in touch tolerances: near 2 every bar sits at an edge.
            "height_tolerances": (
                round((self.high - self.low) / self.touch_tolerance, 2)
                if self.touch_tolerance
                else None
            ),
            # The edge check against closes, from every bar of the span.
            "closes": {
                "highest": None if self.close_high is None else clean_price(self.close_high),
                "lowest": None if self.close_low is None else clean_price(self.close_low),
                "above_high": self.closes_above_high,
                "below_low": self.closes_below_low,
            },
        }


@dataclass(frozen=True, slots=True)
class TimeframeView:
    """One timeframe of a top-down summary."""

    timeframe: str
    state: TrendState | None
    strength: Strength | None = None
    adx: float | None = None
    last_close: float | None = None
    last_time: int | None = None
    bars: int = 0
    intraday: bool = False
    last_swings: tuple[Swing, ...] = ()
    active_zone: Zone | None = None
    evidence: tuple[Evidence, ...] = ()
    error: Mapping[str, str] | None = None
    last_close_provisional: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "timeframe": self.timeframe,
            "state": self.state,
            "strength": self.strength,
            "adx": clean_number(self.adx, 2),
            "last_close": None if self.last_close is None else clean_price(self.last_close),
            "last_close_provisional": self.last_close_provisional,
            "last_time": self.last_time,
            "last_time_ist": (
                None
                if self.last_time is None
                else ist_label(self.last_time, intraday=self.intraday)
            ),
            "bars": self.bars,
            "last_swings": [s.to_dict(intraday=self.intraday) for s in self.last_swings],
            "active_zone": (
                None
                if self.active_zone is None
                else self.active_zone.to_dict(intraday=self.intraday)
            ),
            "evidence": [e.to_dict() for e in self.evidence],
            "error": None if self.error is None else dict(self.error),
        }


@dataclass(frozen=True, slots=True)
class Conflict:
    """Two adjacent timeframes (higher first) that disagree."""

    higher: str
    lower: str
    higher_state: TrendState
    lower_state: TrendState
    kind: Literal["opposite", "pause"]
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "higher": self.higher,
            "lower": self.lower,
            "higher_state": self.higher_state,
            "lower_state": self.lower_state,
            "kind": self.kind,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class TopDownSummary:
    symbol: str
    exchange: str
    per_timeframe: tuple[TimeframeView, ...]
    alignment: Alignment
    conflicts: tuple[Conflict, ...]
    # Which timeframes of the stack were analysed and which failed. With any
    # missing, ``alignment`` is "mixed" and ``analysed_alignment`` holds the
    # alignment of the analysed ones alone, so a partial check is never
    # reported as "all timeframes aligned".
    analysed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    analysed_alignment: Alignment | None = None

    @property
    def partial(self) -> bool:
        return bool(self.missing)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "symbol": self.symbol,
            "exchange": self.exchange,
            "timeframes": [v.timeframe for v in self.per_timeframe],
            "per_timeframe": [v.to_dict() for v in self.per_timeframe],
            "alignment": self.alignment,
            "analysed": list(self.analysed),
            "missing": list(self.missing),
            "partial": self.partial,
            "analysed_alignment": self.analysed_alignment,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }
        if self.partial:
            out["warnings"] = [
                {
                    "code": "topdown_partial",
                    "text": (
                        f"Only {len(self.analysed)} of {len(self.per_timeframe)} timeframes "
                        f"were analysed (missing: {', '.join(self.missing)}); the alignment "
                        "is not a full top-down check."
                    ),
                }
            ]
        return out
