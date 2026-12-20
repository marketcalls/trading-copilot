"""Map the agent's reading of an image onto the real chart, deterministically.

The model looks at an image in its own turn and records what it sees with
``record_image_markings``: rough prices and dates, because a picture gives
intent, not exact numbers. This module turns those estimates into drawing
candidates the chart accepts, without any model call:

* every estimated time is snapped to the nearest real bar of the timeframe
  (and the distance in bars is reported, so a date that falls between bars
  or outside the loaded data is visible);
* every estimated price is snapped to the instrument's tick and kept inside
  the anchor bar's range plus the saved tolerance (the same rule
  ``AnnotationService.propose`` applies), and a price that had to be moved
  is reported with how far;
* each price is cross-checked against the confirmed swings of the window:
  the nearest swing, the distance in price, in percent and in ATR.

Candidates carry ``price_source: 'estimated_image'`` on every point: the
chart labels them "estimated from image" until the user accepts the drawing
or the agent confirms the price against data. Prices are pre-snapped here,
so the annotation service keeps that source instead of turning it into
"snapped".

Everything here is pure (bars, ATR and swings come in as lists), so the
rules are tested without a database.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from app.adapters.openalgo.exchanges import IST
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.geometry import BarSeries, price_tolerance, snap_to_tick, time_label

PRICE_SOURCE: Final = "estimated_image"
# 1990-01-01 to 2100-01-01: an estimated time outside this is not a chart date.
MIN_EPOCH: Final = 631_152_000
MAX_EPOCH: Final = 4_102_444_800
# Bars searched on each side of an estimated time for one that holds the price.
LEVEL_SEARCH_BARS: Final = 5
_TIME_FORMATS: Final[tuple[str, ...]] = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d %b %Y",
    "%d %B %Y",
    "%d %b %Y %H:%M",
    "%d-%m-%Y",
    "%d/%m/%Y",
)
ZONE_WORDS: Final[tuple[str, ...]] = ("supply", "demand", "consolidation", "balance")


class MappingError(ValueError):
    """One marking cannot be mapped; the message says what is missing."""


def parse_time_est(value: Any) -> int:
    """UTC epoch seconds of an estimated time (IST date or date-time, or epoch seconds)."""
    if isinstance(value, bool):
        raise MappingError("a time estimate must be a date, a date-time or epoch seconds")
    if isinstance(value, int | float):
        if not math.isfinite(float(value)):
            raise MappingError("a time estimate must be finite")
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        number = int(text) if text.isdigit() else _parse_text_time(text)
    else:
        raise MappingError("a time estimate must be a date, a date-time or epoch seconds")
    if not MIN_EPOCH <= number <= MAX_EPOCH:
        raise MappingError(f"time estimate {value!r} is out of range")
    return number


def _parse_text_time(text: str) -> int:
    for fmt in _TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)  # noqa: DTZ007  (IST is attached next)
        except ValueError:
            continue
        return int(parsed.replace(tzinfo=IST).astimezone(UTC).timestamp())
    raise MappingError(
        f"time estimate {text!r} is not a date: use YYYY-MM-DD or YYYY-MM-DD HH:MM (IST)"
    )


def marking_times(marking: Mapping[str, Any]) -> list[int]:
    """Every time a marking estimates (validated), in the order given."""
    times: list[int] = []
    if marking.get("time_est") is not None:
        times.append(parse_time_est(marking["time_est"]))
    for value in marking.get("time_range_est") or []:
        times.append(parse_time_est(value))
    return times


@dataclass(frozen=True, slots=True)
class SwingPoint:
    time: int
    price: float
    kind: str
    label: str | None = None


@dataclass(slots=True)
class MapInputs:
    """What the mapping needs: bars with ATR aligned, swings, tick and tolerances."""

    bars: Sequence[Mapping[str, Any]]
    atr: Sequence[float | None]
    swings: Sequence[SwingPoint]
    tick: float
    tolerances: ChartTolerances
    image_ref: str

    def __post_init__(self) -> None:
        if len(self.atr) not in (0, len(self.bars)):
            raise ValueError("atr must have one value per bar")
        times = [int(b["time"]) for b in self.bars]
        if times != sorted(times):
            raise ValueError("bars must be oldest first")


class _Mapper:
    def __init__(self, inputs: MapInputs) -> None:
        self.inputs = inputs
        self.series = BarSeries(inputs.bars)
        self.times = self.series.times
        gaps = [b - a for a, b in zip(self.times, self.times[1:], strict=False) if b > a]
        self.spacing = int(statistics.median(gaps[-50:])) if gaps else 86_400

    # Time.

    def snap_time(self, estimate: int) -> tuple[int, dict[str, Any]]:
        index = self.series.nearest_index(estimate)
        if index is None:
            raise MappingError("no bars are loaded for this window")
        bar_time = self.times[index]
        report: dict[str, Any] = {
            "estimated": estimate,
            "estimated_label": time_label(estimate),
            "bar_time": bar_time,
            "bar_label": time_label(bar_time),
            "bars_off": round((bar_time - estimate) / self.spacing, 2),
        }
        if estimate < self.times[0] - self.spacing or estimate > self.times[-1] + self.spacing:
            report["outside_loaded_bars"] = True
        return index, report

    # Price.

    def _atr_at(self, index: int) -> float | None:
        atr = self.inputs.atr
        if not atr:
            return None
        value = atr[index] if index < len(atr) else None
        if value is None:
            value = next((v for v in reversed(atr[: index + 1]) if v is not None), None)
        return value

    def _bounds(self, index: int, low: float, high: float, pct: float) -> tuple[float, float]:
        tol = self.inputs.tolerances
        close = float(self.series.bar(index)["close"])
        allowed = price_tolerance(close, self.inputs.tick, pct, tol.price_tolerance_ticks)
        return low - allowed, high + allowed

    def place(self, estimate: float, lo: float, hi: float) -> tuple[float, bool]:
        """``estimate`` snapped to the tick and kept within [lo, hi]; (price, moved)."""
        tick = self.inputs.tick
        clamped = min(max(estimate, lo), hi)
        price = snap_to_tick(clamped, tick)
        if price > hi:
            price = snap_to_tick(price - tick, tick)
        if price < lo:
            price = snap_to_tick(price + tick, tick)
        moved = not (lo <= estimate <= hi)
        return price, moved

    def cross_check(self, price: float, index: int) -> dict[str, Any]:
        bar = self.series.bar(index)
        low, high = float(bar["low"]), float(bar["high"])
        atr = self._atr_at(index)
        check: dict[str, Any] = {
            "price": price,
            "bar_low": low,
            "bar_high": high,
            "within_bar_range": low <= price <= high,
            "atr": round(atr, 6) if atr else None,
            "nearest_swing": None,
        }
        swings = self.inputs.swings
        if swings:
            nearest = min(swings, key=lambda s: (abs(s.price - price), -s.time))
            distance = price - nearest.price
            check["nearest_swing"] = {
                "time": nearest.time,
                "time_label": time_label(nearest.time),
                "price": nearest.price,
                "kind": nearest.kind,
                "label": nearest.label,
                "distance": round(distance, 6),
                "distance_pct": round(distance / nearest.price * 100, 4) if nearest.price else None,
                "distance_atr": round(distance / atr, 3) if atr else None,
            }
        return check

    # Markings.

    def map(self, index: int, marking: Mapping[str, Any]) -> dict[str, Any]:
        kind = marking.get("kind")
        handler = {
            "level": self._level,
            "zone": self._zone,
            "trendline": self._trendline,
            "label": self._label,
            "arrow": self._label,
        }.get(str(kind))
        if handler is None:
            raise MappingError(f"unknown marking kind {kind!r}")
        result = handler(marking)
        candidate = result["candidate"]
        candidate["label"] = _short(marking.get("label")) or candidate.get("label")
        candidate["note"] = _note(marking, self.inputs.image_ref)
        return {
            "marking_index": index,
            "kind": kind,
            "label": marking.get("label"),
            "confidence": marking.get("confidence"),
            **result,
        }

    def _price_of(self, marking: Mapping[str, Any]) -> float:
        if marking.get("price_est") is not None:
            return float(marking["price_est"])
        prices = marking.get("price_range_est") or []
        if len(prices) == 2:
            return (float(prices[0]) + float(prices[1])) / 2
        raise MappingError("a price estimate (price_est or price_range_est) is needed")

    def _level(self, marking: Mapping[str, Any]) -> dict[str, Any]:
        estimate = self._price_of(marking)
        times = marking_times(marking)
        reports: list[dict[str, Any]] = []
        if times:
            indexes = [self.snap_time(t) for t in times]
            reports = [r for _, r in indexes]
            first, last = sorted((indexes[0][0], indexes[-1][0]))
            if len(times) == 1:
                first = max(0, first - LEVEL_SEARCH_BARS)
                last = min(len(self.times) - 1, last + LEVEL_SEARCH_BARS)
            centre = indexes[0][0]
        else:
            first, last, centre = 0, len(self.times) - 1, len(self.times) - 1
        anchor = self._bar_holding(estimate, first, last, centre)
        bar = self.series.bar(anchor)
        lo, hi = self._bounds(
            anchor,
            float(bar["low"]),
            float(bar["high"]),
            self.inputs.tolerances.price_tolerance_pct,
        )
        price, moved = self.place(estimate, lo, hi)
        if not reports:
            reports = [
                {"bar_time": self.times[anchor], "bar_label": time_label(self.times[anchor])}
            ]
        return {
            "candidate": {
                "tool": "hline",
                "semantic": "level",
                "points": [_point(self.times[anchor], price)],
            },
            "estimated_prices": [estimate],
            "snapped_times": reports,
            "adjusted": moved,
            "cross_check": [self.cross_check(price, anchor)],
        }

    def _bar_holding(self, price: float, first: int, last: int, centre: int) -> int:
        """The bar in [first, last] whose range holds ``price`` (closest to centre),
        else the bar whose range comes closest to it."""
        best: tuple[float, int, int] | None = None
        for i in range(first, last + 1):
            bar = self.series.bar(i)
            low, high = float(bar["low"]), float(bar["high"])
            gap = 0.0 if low <= price <= high else min(abs(price - low), abs(price - high))
            key = (gap, abs(i - centre), -i)
            if best is None or key < best:
                best = key
        assert best is not None  # noqa: S101  (the window always has a bar)
        return -best[2]

    def _two_times(self, marking: Mapping[str, Any]) -> tuple[list[int], list[dict[str, Any]]]:
        times = marking_times(marking)
        if not times:
            raise MappingError("a time estimate (time_est or time_range_est) is needed")
        snapped = [self.snap_time(t) for t in times[:2]]
        indexes = [i for i, _ in snapped]
        reports = [r for _, r in snapped]
        if len(indexes) == 1:
            # "From 12 Mar": the drawing runs to the newest bar.
            indexes.append(len(self.times) - 1)
            reports.append(
                {"bar_time": self.times[-1], "bar_label": time_label(self.times[-1]), "open": True}
            )
        return indexes, reports

    def _zone(self, marking: Mapping[str, Any]) -> dict[str, Any]:
        prices = marking.get("price_range_est") or []
        if len(prices) != 2:
            raise MappingError("a zone needs price_range_est [low, high]")
        top_est, bottom_est = max(map(float, prices)), min(map(float, prices))
        indexes, reports = self._two_times(marking)
        first, last = sorted(indexes)
        if first == last:
            if last + 1 < len(self.times):
                last += 1
            elif first > 0:
                first -= 1
            else:
                raise MappingError("a zone needs two different bars")
        low, high = self.series.span(first, last)
        pct = self.inputs.tolerances.zone_tolerance_pct
        top_lo, top_hi = self._bounds(first, low, high, pct)
        bottom_lo, bottom_hi = self._bounds(last, low, high, pct)
        top, top_moved = self.place(top_est, top_lo, top_hi)
        bottom, bottom_moved = self.place(bottom_est, bottom_lo, bottom_hi)
        if top == bottom:
            raise MappingError("the zone's top and bottom fall on the same price after snapping")
        semantic = _zone_semantic(marking)
        return {
            "candidate": {
                "tool": "zone",
                "semantic": semantic,
                "points": [_point(self.times[first], top), _point(self.times[last], bottom)],
            },
            "estimated_prices": [top_est, bottom_est],
            "snapped_times": reports,
            "adjusted": top_moved or bottom_moved,
            "cross_check": [self.cross_check(top, first), self.cross_check(bottom, last)],
        }

    def _trendline(self, marking: Mapping[str, Any]) -> dict[str, Any]:
        prices = marking.get("price_range_est") or []
        times = marking.get("time_range_est") or []
        if len(prices) != 2 or len(times) != 2:
            raise MappingError(
                "a trendline needs time_range_est [start, end] and price_range_est "
                "[price at start, price at end]"
            )
        snapped = [self.snap_time(parse_time_est(t)) for t in times]
        (i0, r0), (i1, r1) = snapped
        if i0 == i1:
            raise MappingError("the trendline's two ends fall on the same bar")
        points, checks, moved_any = [], [], False
        pct = self.inputs.tolerances.price_tolerance_pct
        for index, estimate in ((i0, float(prices[0])), (i1, float(prices[1]))):
            bar = self.series.bar(index)
            lo, hi = self._bounds(index, float(bar["low"]), float(bar["high"]), pct)
            price, moved = self.place(estimate, lo, hi)
            moved_any = moved_any or moved
            points.append(_point(self.times[index], price))
            checks.append(self.cross_check(price, index))
        if points[0]["time"] > points[1]["time"]:
            points.reverse()
            checks.reverse()
        rising = points[1]["price"] > points[0]["price"]
        return {
            "candidate": {
                "tool": "trendline",
                "semantic": "trend_up" if rising else "trend_down",
                "points": points,
            },
            "estimated_prices": [float(prices[0]), float(prices[1])],
            "snapped_times": [r0, r1],
            "adjusted": moved_any,
            "cross_check": checks,
        }

    def _label(self, marking: Mapping[str, Any]) -> dict[str, Any]:
        times = marking_times(marking)
        if not times:
            raise MappingError("a label needs a time estimate (time_est)")
        index, report = self.snap_time(times[0])
        bar = self.series.bar(index)
        try:
            estimate = self._price_of(marking)
        except MappingError:
            estimate = float(bar["high"])  # no price: place it at the bar high
        pct = self.inputs.tolerances.text_tolerance_pct
        lo, hi = self._bounds(index, float(bar["low"]), float(bar["high"]), pct)
        price, moved = self.place(estimate, lo, hi)
        semantic = "observation" if marking.get("kind") == "arrow" else "note"
        return {
            "candidate": {
                "tool": "text",
                "semantic": semantic,
                "label": "Image note",
                "points": [_point(self.times[index], price)],
            },
            "estimated_prices": [estimate],
            "snapped_times": [report],
            "adjusted": moved,
            "cross_check": [self.cross_check(price, index)],
        }


def _point(time: int, price: float) -> dict[str, Any]:
    return {"time": time, "price": price, "price_source": PRICE_SOURCE}


def _short(value: Any) -> str | None:
    return value.strip()[:120] or None if isinstance(value, str) else None


def _note(marking: Mapping[str, Any], image_ref: str) -> str:
    parts = [f"Estimated from image {image_ref}."]
    if isinstance(marking.get("notes"), str) and marking["notes"].strip():
        parts.append(marking["notes"].strip()[:400])
    return " ".join(parts)


def _zone_semantic(marking: Mapping[str, Any]) -> str:
    text = f"{marking.get('label') or ''} {marking.get('notes') or ''}".lower()
    return next((w for w in ZONE_WORDS if w in text), "balance")


def map_markings(
    markings: Sequence[Mapping[str, Any]], inputs: MapInputs
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(candidates, failed) for each marking, in order. Never raises for one marking."""
    if not inputs.bars:
        raise MappingError("no bars are loaded for this window")
    mapper = _Mapper(inputs)
    candidates: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for index, marking in enumerate(markings):
        try:
            candidates.append(mapper.map(index, marking))
        except MappingError as exc:
            failed.append({"marking_index": index, "kind": marking.get("kind"), "error": str(exc)})
    return candidates, failed


def window_of(markings: Sequence[Mapping[str, Any]]) -> tuple[int, int] | None:
    """The [earliest, latest] time any marking estimates, or None."""
    times: list[int] = []
    for marking in markings:
        try:
            times.extend(marking_times(marking))
        except MappingError:
            continue
    return (min(times), max(times)) if times else None
