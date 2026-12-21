"""Anchor validation for drawings: real bar times, tick snapping, price tolerance.

Prices are "hybrid" (docs/phase0-research.md b1 and the Phase 3 decisions):
the proposer gives time and price anchors, and the server checks them
against the bars the chart will show.

- Every anchor time must be the exact time of a bar on the annotation's
  timeframe (UTC seconds as /api/bars sends them; a D bar is stamped at IST
  midnight, which is 18:30 UTC the day before). A time that is not a bar is
  rejected with the nearest valid bar times as hints, so the proposer can
  retry with a real one instead of the server guessing.
- Every price is snapped to the instrument's tick size with decimal
  arithmetic (0.05 and 0.0025 ticks are not exact in binary floating point),
  except a price that equals an OHLC value of the anchor bar (or of a zone's
  bars): that is a real traded price, kept exactly with its source, even
  when today's tick size is coarser than the tick it traded on.
- The snapped price must lie within the bar range plus a tolerance read from
  the saved settings (app/services/chart/chart_settings.py).

A human drag is treated differently (:func:`snap_human_points`): the human
is the authority on where a drawing belongs, so the times are snapped to the
nearest bar and the prices to the tick, with no range check.

Everything here is pure: bars come in as a list, so the rules can be tested
without a database or a network.
"""

from __future__ import annotations

import bisect
import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, DecimalException
from typing import Any, Final

from app.adapters.openalgo.exchanges import IST
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.errors import ChartValidationError, GeometryError
from app.services.chart.semantics import SWING_HIGH_LABELS

POINT_COUNTS: Final[dict[str, int]] = {
    "zone": 2,
    "trendline": 2,
    "ray": 2,
    "hline": 1,
    "vline": 1,
    "text": 1,
    "swing": 1,
}
# Price sources a proposer may claim; "snapped" and "human" are set here.
PROPOSER_PRICE_SOURCES: Final[frozenset[str]] = frozenset({"tool", "estimated_image"})
# Upper bound for anchor times, the same as /api/bars (2100-01-01).
MAX_EPOCH: Final = 4_102_444_800
# Upper bound for any price. No listed instrument trades anywhere near it,
# so a larger number is a units mix-up by the proposer, and refusing it here
# keeps the decimal arithmetic below inside its precision.
MAX_PRICE: Final = 1e12
# A local decimal context with room for MAX_PRICE at the finest tick, so the
# tick arithmetic never depends on (or changes) the thread's global context.
_DECIMAL: Final = Context(prec=60)
# Keys a client may send on a point; anything else is ignored, except the
# viewport keys, which are refused (adapter.reject_viewport_keys).
_POINT_KEYS: Final[frozenset[str]] = frozenset({"time", "price", "price_source"})


@dataclass(frozen=True, slots=True)
class RawPoint:
    time: int
    price: float | None
    source: str


class BarSeries:
    """Bars of one timeframe, indexed by time for exact and nearest lookups."""

    __slots__ = ("_bars", "_index", "_times")

    def __init__(self, bars: Sequence[Mapping[str, Any]]) -> None:
        ordered = sorted(bars, key=lambda bar: int(bar["time"]))
        self._bars = ordered
        self._times = [int(bar["time"]) for bar in ordered]
        self._index = {t: i for i, t in enumerate(self._times)}

    def __len__(self) -> int:
        return len(self._times)

    @property
    def times(self) -> list[int]:
        return list(self._times)

    def bar(self, index: int) -> Mapping[str, Any]:
        return self._bars[index]

    def index_of(self, time: int) -> int | None:
        return self._index.get(time)

    def nearest_index(self, time: int) -> int | None:
        """Index of the bar closest in time (the earlier one on a tie)."""
        if not self._times:
            return None
        pos = bisect.bisect_left(self._times, time)
        if pos == 0:
            return 0
        if pos >= len(self._times):
            return len(self._times) - 1
        before, after = self._times[pos - 1], self._times[pos]
        return pos - 1 if time - before <= after - time else pos

    def nearest_times(self, time: int, count: int) -> list[int]:
        """Up to ``count`` bar times closest to ``time``, closest first."""
        if not self._times or count <= 0:
            return []
        pos = bisect.bisect_left(self._times, time)
        left, right = pos - 1, pos
        found: list[int] = []
        while len(found) < count and (left >= 0 or right < len(self._times)):
            take_left = right >= len(self._times) or (
                left >= 0 and time - self._times[left] <= self._times[right] - time
            )
            if take_left:
                found.append(self._times[left])
                left -= 1
            else:
                found.append(self._times[right])
                right += 1
        return found

    def span(self, first: int, last: int) -> tuple[float, float]:
        """(lowest low, highest high) of the bars between two indexes, both included."""
        lo, hi = sorted((first, last))
        bars = self._bars[lo : hi + 1]
        return min(float(b["low"]) for b in bars), max(float(b["high"]) for b in bars)


# Formatting for hints.


def time_label(ts: int) -> str:
    """IST label for a bar time: the date alone at IST midnight, else date and time."""
    local = datetime.fromtimestamp(ts, tz=UTC).astimezone(IST)
    if local.hour == 0 and local.minute == 0 and local.second == 0:
        return local.date().isoformat()
    return local.strftime("%Y-%m-%d %H:%M IST")


def _time_hint(ts: int) -> dict[str, Any]:
    return {"time": ts, "label": time_label(ts)}


def _bar_hint(bar: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **_time_hint(int(bar["time"])),
        "high": float(bar["high"]),
        "low": float(bar["low"]),
        "close": float(bar["close"]),
    }


# Ticks.


def _decimal(value: float) -> Decimal:
    try:
        return Decimal(repr(float(value)))
    except (DecimalException, ValueError, OverflowError) as exc:
        raise ChartValidationError(f"not a number: {value!r}") from exc


def tick_decimals(tick: float) -> int:
    """Decimal places of a tick size: 0.05 -> 2, 0.0025 -> 4, 1 -> 0."""
    exponent = _decimal(tick).normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def snap_to_tick(price: float, tick: float) -> float:
    """``price`` rounded to the nearest multiple of ``tick`` (half away from zero).

    Decimal arithmetic on the shortest repr of both numbers: 101.03 on a 0.05
    tick is 101.05, not 101.05000000000001, and 0.0025 ticks stay exact.
    """
    if not tick or tick <= 0 or not math.isfinite(tick):
        raise ChartValidationError("tick size must be a positive number")
    if not math.isfinite(price) or abs(price) > MAX_PRICE:
        raise ChartValidationError(f"price {price!r} is out of range (at most {MAX_PRICE:g})")
    try:
        step = _decimal(tick)
        count = _DECIMAL.divide(_decimal(price), step).to_integral_value(
            rounding=ROUND_HALF_UP, context=_DECIMAL
        )
        exponent = Decimal(1).scaleb(-tick_decimals(tick))
        snapped = _DECIMAL.multiply(count, step).quantize(exponent, context=_DECIMAL)
    except DecimalException as exc:
        # Defensive: the bounds above keep every operand in range, so this
        # only fires on a tick size no exchange uses.
        raise ChartValidationError(f"price {price!r} cannot be snapped to tick {tick!r}") from exc
    return float(snapped)


def price_tolerance(reference: float, tick: float, pct: float, ticks: int) -> float:
    """Allowed distance from the bar range: the larger of N ticks and pct of the price."""
    return max(ticks * tick, abs(reference) * pct / 100.0)


# Parsing.


def _number(value: Any, what: str) -> float:
    # bool is an int in Python; true/false is never a time or a price.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ChartValidationError(f"{what} must be a number")
    try:
        # A JSON big int (10**400) does not fit a float.
        number = float(value)
    except OverflowError:
        raise ChartValidationError(f"{what} is out of range") from None
    if not math.isfinite(number):
        raise ChartValidationError(f"{what} must be a finite number")
    return number


def parse_points(tool: str, raw: Any, *, price_required: bool = True) -> list[RawPoint]:
    """Check the shape of a points list: count for the tool, types, ranges."""
    expected = POINT_COUNTS.get(tool)
    if expected is None:
        raise ChartValidationError(f"unknown tool {tool!r}")
    if not isinstance(raw, list):
        raise ChartValidationError("points must be a list")
    if len(raw) != expected:
        raise ChartValidationError(f"{tool} needs exactly {expected} point(s), got {len(raw)}")
    points: list[RawPoint] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ChartValidationError(f"point {i} must be an object with time and price")
        time_value = _number(item.get("time"), f"point {i} time")
        if time_value != int(time_value):
            raise ChartValidationError(f"point {i} time must be whole UTC seconds")
        ts = int(time_value)
        if not 0 < ts <= MAX_EPOCH:
            raise ChartValidationError(f"point {i} time is out of range")
        price_value = item.get("price")
        price: float | None
        if price_value is None and (tool == "vline" or not price_required):
            price = None
        else:
            price = _number(price_value, f"point {i} price")
            if price <= 0:
                raise ChartValidationError(f"point {i} price must be positive")
            if price > MAX_PRICE:
                raise ChartValidationError(
                    f"point {i} price {price:g} is out of range (at most {MAX_PRICE:g})"
                )
        source = item.get("price_source", "tool")
        if source not in PROPOSER_PRICE_SOURCES:
            source = "tool"
        points.append(RawPoint(ts, price, str(source)))
    return points


# Proposals.


def _require_bar(series: BarSeries, point: RawPoint, i: int, hint_count: int) -> int:
    index = series.index_of(point.time)
    if index is not None:
        return index
    nearest = series.nearest_times(point.time, hint_count)
    hints = {
        "point": i,
        "requested": _time_hint(point.time),
        "nearest_bar_times": [_time_hint(t) for t in nearest],
    }
    if not nearest:
        raise GeometryError(f"point {i}: no bars are available near this time", hints=hints)
    raise GeometryError(
        f"point {i}: {point.time} ({time_label(point.time)}) is not a bar time on this "
        f"timeframe; nearest: {', '.join(time_label(t) for t in nearest)}",
        hints=hints,
    )


def _check_range(
    i: int, price: float, low: float, high: float, tolerance: float, context: dict[str, Any]
) -> None:
    lo, hi = low - tolerance, high + tolerance
    if lo <= price <= hi:
        return
    raise GeometryError(
        f"point {i}: price {price} is outside the bar range {low} to {high} "
        f"(tolerance {round(tolerance, 8)})",
        hints={**context, "point": i, "price": price, "allowed": [round(lo, 8), round(hi, 8)]},
    )


# OHLC fields whose exact values a proposal may cite without tick snapping.
_OHLC: Final = ("open", "high", "low", "close")


def _price_key(value: float) -> float:
    return round(float(value), 8)


def _bar_prices(series: BarSeries, first: int, last: int) -> frozenset[float]:
    """The exact OHLC values of the bars between two indexes, both included."""
    lo, hi = sorted((first, last))
    found: set[float] = set()
    for index in range(lo, hi + 1):
        bar = series.bar(index)
        for name in _OHLC:
            value = bar.get(name)
            if isinstance(value, int | float) and math.isfinite(float(value)):
                found.add(_price_key(value))
    return frozenset(found)


# The finest price step Indian exchanges have used for listed stocks and
# indices (one paisa); a currency tick finer than that is today's tick anyway.
HISTORIC_GRID: Final = 0.01


def _on_historic_grid(price: float, tick: float) -> bool:
    """True when ``price`` is a whole number of paise, on a grid finer than ``tick``."""
    if tick <= HISTORIC_GRID:
        return False  # today's tick is already this fine: snapping changes nothing real
    steps = price / HISTORIC_GRID
    return abs(steps - round(steps)) < 1e-6


def _snapped(
    point: RawPoint, tick: float, exact: frozenset[float] = frozenset()
) -> tuple[float, str]:
    """The stored price and its source.

    A price equal to an OHLC value of the anchor bar (or of a zone's bars)
    is a real traded price and is kept as is: the instrument's tick size
    today may be coarser than it was then (SBIN closed at 569.55 on a 0.05
    tick; the symbol table now says 0.1), and moving it would make the
    drawing disagree with the data and the answer that cites it. Only a
    price on an exchange grid finer than today's tick counts (a whole
    multiple of ``HISTORIC_GRID``, for example a 0.05 tick price); any
    other value (an adjusted or computed bar) is snapped as before.
    """
    assert point.price is not None  # noqa: S101  (callers handle vline's None)
    if (
        point.source != "estimated_image"
        and _price_key(point.price) in exact
        and _on_historic_grid(point.price, tick)
    ):
        return float(point.price), point.source
    price = snap_to_tick(point.price, tick)
    # A price estimated from an image stays labelled as an estimate: rounding
    # it to the tick is not a confirmation against the data.
    if point.source == "estimated_image":
        return price, point.source
    return price, point.source if price == point.price else "snapped"


def validate_proposal(
    tool: str,
    semantic: str,
    raw_points: Any,
    series: BarSeries,
    tick: float,
    settings: ChartTolerances,
) -> list[dict[str, Any]]:
    """Normalized points ``[{time, price, price_source}]`` for a proposal, or GeometryError."""
    points = parse_points(tool, raw_points)
    indexes = [_require_bar(series, p, i, settings.hint_count) for i, p in enumerate(points)]
    if POINT_COUNTS[tool] == 2 and points[0].time == points[1].time:
        raise GeometryError(f"{tool} needs two different bar times")

    out: list[dict[str, Any]] = []
    for i, (point, index) in enumerate(zip(points, indexes, strict=True)):
        bar = series.bar(index)
        close = float(bar["close"])
        if point.price is None:  # vline without a price: anchor it on the close
            out.append(
                {"time": point.time, "price": snap_to_tick(close, tick), "price_source": "snapped"}
            )
            continue
        span = (indexes[0], indexes[1]) if tool == "zone" else (index, index)
        price, source = _snapped(point, tick, _bar_prices(series, *span))
        context = {"bar": _bar_hint(bar)}
        if tool == "zone":
            low, high = series.span(indexes[0], indexes[1])
            tol = price_tolerance(
                close, tick, settings.zone_tolerance_pct, settings.price_tolerance_ticks
            )
            _check_range(i, price, low, high, tol, {"span": {"low": low, "high": high}})
        elif tool == "swing":
            tol = price_tolerance(
                close, tick, settings.price_tolerance_pct, settings.price_tolerance_ticks
            )
            extreme = float(bar["high"]) if semantic in SWING_HIGH_LABELS else float(bar["low"])
            _check_range(i, price, extreme, extreme, tol, context)
        elif tool == "text":
            tol = price_tolerance(
                close, tick, settings.text_tolerance_pct, settings.price_tolerance_ticks
            )
            _check_range(i, price, float(bar["low"]), float(bar["high"]), tol, context)
        elif tool != "vline":
            tol = price_tolerance(
                close, tick, settings.price_tolerance_pct, settings.price_tolerance_ticks
            )
            _check_range(i, price, float(bar["low"]), float(bar["high"]), tol, context)
        out.append({"time": point.time, "price": price, "price_source": source})

    if tool == "zone" and out[0]["price"] == out[1]["price"]:
        raise GeometryError("a zone needs two different prices (its top and bottom)")
    return out


# Human corrections.


def _typical_spacing(times: Sequence[int]) -> int | None:
    """Median gap between the newest bars (None with fewer than two bars)."""
    recent = times[-21:]
    gaps = sorted(b - a for a, b in itertools.pairwise(recent) if b > a)
    return gaps[len(gaps) // 2] if gaps else None


def _check_inside(series: BarSeries, point: RawPoint, i: int) -> None:
    """Refuse a moved anchor beyond the first or last bar instead of clamping it.

    Clamping silently changes the geometry: a trend line handle pushed past
    the newest bar would be pulled back onto it, which changes the slope.
    """
    times = series.times
    spacing = _typical_spacing(times)
    if spacing is None:
        return
    slack = spacing // 2
    if point.time > times[-1] + slack:
        raise GeometryError(
            f"point {i}: {time_label(point.time)} is after the newest bar "
            f"({time_label(times[-1])}); move it onto a bar",
            hints={"point": i, "newest_bar": _time_hint(times[-1])},
        )
    if point.time < times[0] - slack:
        raise GeometryError(
            f"point {i}: {time_label(point.time)} is before the oldest available bar "
            f"({time_label(times[0])}); move it onto a bar",
            hints={"point": i, "oldest_bar": _time_hint(times[0])},
        )


def snap_human_points(
    tool: str,
    raw_points: Any,
    series: BarSeries,
    tick: float,
    *,
    unchanged: Mapping[int, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Points from a human drag: nearest bar time, tick-snapped price, no range check.

    ``unchanged`` maps a point index to the stored point the human did not
    move; it is kept exactly as stored (time, price and provenance), so an
    anchor outside the bars the chart had loaded is never shifted. A moved
    anchor beyond the first or last bar is refused, not clamped.
    """
    points = parse_points(tool, raw_points)
    keep = dict(unchanged or {})
    if not len(series) and len(keep) < len(points):
        raise GeometryError("no bars are available to anchor this drawing on")
    out: list[dict[str, Any]] = []
    for i, point in enumerate(points):
        if i in keep:
            out.append(dict(keep[i]))
            continue
        _check_inside(series, point, i)
        index = series.nearest_index(point.time)
        assert index is not None  # noqa: S101  (series is not empty)
        bar = series.bar(index)
        price = point.price if point.price is not None else float(bar["close"])
        out.append(
            {"time": int(bar["time"]), "price": snap_to_tick(price, tick), "price_source": "human"}
        )
    if POINT_COUNTS[tool] == 2 and out[0]["time"] == out[1]["time"]:
        raise GeometryError(f"{tool} needs two different bar times after snapping")
    if tool == "zone" and out[0]["price"] == out[1]["price"]:
        raise GeometryError("a zone needs two different prices (its top and bottom)")
    return out


def point_window(points: Sequence[RawPoint | Mapping[str, Any]]) -> tuple[int, int]:
    """(earliest, latest) anchor time of a points list."""
    times = [p.time if isinstance(p, RawPoint) else int(p["time"]) for p in points]
    return min(times), max(times)


def unexpected_point_keys(raw: Any) -> list[str]:
    """Keys on client points that are not part of the contract (reported, then ignored)."""
    if not isinstance(raw, list):
        return []
    keys: set[str] = set()
    for item in raw:
        if isinstance(item, Mapping):
            keys.update(str(k) for k in item if k not in _POINT_KEYS)
    return sorted(keys)
