"""Run a resolved indicator on a frame of bars (pure, synchronous).

Nothing here fetches data or touches the database: the service hands in the
bars, the catalogue's self-test hands in synthetic ones. All calculation is
done by ``openalgo.ta``; this module only wires columns to SDK arguments and
names the returned series.

Inputs are passed as pandas Series indexed by an IST DatetimeIndex. The SDK
reads bar times from that index for anchored indicators (vwap, pivot_points),
and reads them "in its own time zone", so an IST index makes a session the
exchange's trading day rather than a UTC day.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

import numpy as np
import pandas as pd

from app.adapters.openalgo.indicators import library as indicator_library
from app.services.indicator_params import IndicatorError, ResolvedSpec, SeriesInput

logger = logging.getLogger(__name__)

IST_ZONE: Final = "Asia/Kolkata"
# What the SDK raises for a bad combination of values or too few bars.
_EXPECTED_SDK_ERRORS: Final = (
    TypeError,
    ValueError,
    ArithmeticError,
    IndexError,
    KeyError,
    RuntimeError,
)
_OHLC: Final[tuple[str, ...]] = ("open", "high", "low", "close")
_COLUMNS: Final[tuple[str, ...]] = ("open", "high", "low", "close", "volume", "oi")


class IndicatorComputeError(IndicatorError):
    """The SDK refused the call (bad combination of values, too few bars)."""

    error_type = "compute_error"


def build_frame(bars: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """Bars ({time, open, high, low, close, volume, oi}) to a float frame.

    Rows with a missing or non-finite OHLC value are dropped: the SDK's
    rolling sums are cumulative-sum based, so one NaN poisons every later
    value of sma and friends (measured: one NaN at bar 50 of 900 left 37
    finite values). Volume and OI default to 0 when absent.
    """
    if not bars:
        return pd.DataFrame(
            {name: pd.Series(dtype="float64") for name in _COLUMNS},
            index=pd.DatetimeIndex([], tz=IST_ZONE, name="time"),
        )
    times = np.asarray([int(bar["time"]) for bar in bars], dtype="int64")
    data = {
        name: np.asarray([_number(bar.get(name), 0.0) for bar in bars], dtype="float64")
        for name in _COLUMNS
    }
    index = pd.to_datetime(times, unit="s", utc=True).tz_convert(IST_ZONE)
    frame = pd.DataFrame(data, index=pd.DatetimeIndex(index, name="time"))
    finite = np.isfinite(frame[list(_OHLC)].to_numpy()).all(axis=1)
    frame = frame[finite]
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    return frame


def _number(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def frame_times(frame: pd.DataFrame) -> list[int]:
    """Epoch seconds (UTC) of the frame's bars."""
    return [int(ts.timestamp()) for ts in frame.index]


def column_series(frame: pd.DataFrame, column: str) -> pd.Series:
    if column == "hl2":
        return (frame["high"] + frame["low"]) / 2.0
    if column == "hlc3":
        return (frame["high"] + frame["low"] + frame["close"]) / 3.0
    if column == "ohlc4":
        return (frame["open"] + frame["high"] + frame["low"] + frame["close"]) / 4.0
    return frame[column]


def run(
    resolved: ResolvedSpec,
    frame: pd.DataFrame,
    *,
    second: pd.Series | None = None,
    ta_obj: Any = None,
) -> dict[str, np.ndarray]:
    """Compute ``resolved`` on ``frame``; returns {output name: array}.

    ``second`` is the second symbol's close, indexed like ``frame`` (NaN
    where it has no bar). Two-series indicators run only on the bars both
    symbols have and the results are placed back on ``frame``'s index.
    """
    if ta_obj is None:
        ta_obj = indicator_library()

    spec = resolved.spec
    if spec.needs_second_series:
        if second is None:
            raise IndicatorComputeError(f"{spec.name} needs the second symbol's bars")
        aligned = second.reindex(frame.index)
        mask = aligned.notna().to_numpy()
        if not mask.any():
            raise IndicatorComputeError(f"{spec.name}: the two symbols share no bar times")
        sub = run_on(resolved, frame[mask], aligned[mask], ta_obj)
        full: dict[str, np.ndarray] = {}
        for name, values in sub.items():
            filled = np.full(len(frame), np.nan if values.dtype != bool else False, values.dtype)
            filled[mask] = values
            full[name] = filled
        return full
    return run_on(resolved, frame, None, ta_obj)


def run_on(
    resolved: ResolvedSpec,
    frame: pd.DataFrame,
    second: pd.Series | None,
    ta_obj: Any,
) -> dict[str, np.ndarray]:
    spec = resolved.spec
    if frame.empty:
        raise IndicatorComputeError(f"{spec.name}: no bars to compute on")
    kwargs: dict[str, Any] = {}
    for arg, role in spec.inputs:
        if role == "time":
            kwargs[arg] = frame.index
        elif role == "close2":
            kwargs[arg] = second
        else:
            kwargs[arg] = frame[role]
    source_arg = spec.source_arg
    for param in spec.params:
        value = resolved.values.get(param.name)
        if not param.sdk_arg:
            if source_arg is not None and isinstance(value, SeriesInput):
                kwargs[source_arg] = series_values(value, frame, ta_obj)
            continue
        if isinstance(value, SeriesInput):
            kwargs[param.name] = series_values(value, frame, ta_obj)
        else:
            kwargs[param.name] = value

    function = getattr(ta_obj, spec.name)
    try:
        result = function(**kwargs)
    except IndicatorError:
        raise  # a nested reference already explained itself
    except _EXPECTED_SDK_ERRORS as exc:
        raise IndicatorComputeError(f"{spec.name}: {exc}") from exc
    except Exception as exc:
        # Any other SDK exception is still a refusal of this one call (volosc
        # raises RuntimeError on a zero-volume index), never a server error:
        # the item fails with compute_error and a batch keeps its other items.
        # BaseException (KeyboardInterrupt, SystemExit) is not caught.
        logger.debug("ta.%s raised %s", spec.name, type(exc).__name__, exc_info=True)
        raise IndicatorComputeError(f"{spec.name}: {exc}") from exc
    return name_outputs(resolved, result, len(frame))


def series_values(source: SeriesInput, frame: pd.DataFrame, ta_obj: Any) -> pd.Series:
    if source.column is not None:
        return column_series(frame, source.column)
    if source.spec is None or source.output is None:
        raise IndicatorComputeError("a series reference needs a column or an indicator output")
    outputs = run_on(source.spec, frame, None, ta_obj)
    return pd.Series(outputs[source.output], index=frame.index)


def name_outputs(resolved: ResolvedSpec, result: Any, length: int) -> dict[str, np.ndarray]:
    """Map the SDK's return value (one series or a tuple) to output names."""
    values = result if isinstance(result, tuple) else (result,)
    names = [o.name for o in resolved.outputs]
    if len(values) != len(names):
        raise IndicatorComputeError(
            f"{resolved.spec.name} returned {len(values)} series, expected {len(names)} "
            f"({', '.join(names)})"
        )
    named: dict[str, np.ndarray] = {}
    for output, value in zip(resolved.outputs, values, strict=True):
        array = np.asarray(value)
        if array.shape != (length,):
            raise IndicatorComputeError(
                f"{resolved.spec.name}.{output.name} has shape {array.shape}, expected ({length},)"
            )
        if output.type == "bool" or array.dtype == bool:
            named[output.name] = array.astype(bool)
        else:
            named[output.name] = array.astype("float64")
    return named


def to_json_values(array: np.ndarray) -> list[Any]:
    """Array to a JSON-safe list: NaN and infinities become None."""
    if array.dtype == bool:
        return [bool(v) for v in array]
    return [float(v) if math.isfinite(v) else None for v in array.tolist()]


def first_finite(array: np.ndarray) -> int | None:
    """Index of the first finite value (booleans count as finite)."""
    if array.dtype == bool:
        return 0 if len(array) else None
    finite = np.isfinite(array)
    return int(np.argmax(finite)) if finite.any() else None
