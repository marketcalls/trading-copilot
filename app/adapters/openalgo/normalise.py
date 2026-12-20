"""Turn SDK history DataFrames into plain bar rows.

The SDK returns a DataFrame indexed by ``timestamp`` with columns in the order
close, high, low, oi, open, volume. For D, W and M the index is tz-naive and
holds the UTC value of the server's epoch; every other interval is tz-aware
Asia/Kolkata (docs/phase0-research.md, section b2). Both describe the same
instant, so both become the same integer epoch seconds (UTC) here.

Output rows are sorted by time, de-duplicated (first row wins, as in the SDK)
and carry exactly: ts, open, high, low, close, volume, oi.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from typing import Any

import pandas as pd

from app.db.repositories.ohlcv import BarRow

logger = logging.getLogger(__name__)

PRICE_COLUMNS = ("open", "high", "low", "close")
OPTIONAL_COLUMNS = ("volume", "oi")
OUTPUT_COLUMNS = ("ts", *PRICE_COLUMNS, *OPTIONAL_COLUMNS)

_EPOCH_UTC = pd.Timestamp(0, tz="UTC")


class NormaliseError(ValueError):
    """The frame does not have the documented history shape."""


def _epoch_seconds(index: pd.Index) -> pd.Series:
    """Integer epoch seconds (UTC) for a datetime or numeric index."""
    if isinstance(index, pd.DatetimeIndex):
        # Naive means "already UTC" for D/W/M; aware intraday is converted.
        utc = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
        # Unit-agnostic: works for ns, us or s resolution indexes.
        seconds = (utc - _EPOCH_UTC) // pd.Timedelta(seconds=1)
        return pd.Series(seconds, dtype="int64")
    if pd.api.types.is_numeric_dtype(index):
        # Raw epoch seconds, as the REST endpoint sends them.
        return pd.Series(index.astype("int64"), dtype="int64")
    raise NormaliseError("history index is neither datetime nor epoch seconds")


def frame_to_rows(frame: pd.DataFrame) -> list[BarRow]:
    """Normalise one SDK history DataFrame. Raises NormaliseError on bad shape."""
    if not isinstance(frame, pd.DataFrame):
        raise NormaliseError("history result is not a DataFrame")
    if frame.empty:
        return []

    df = frame.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    # Accept a frame where timestamp is still a column rather than the index.
    if "timestamp" in df.columns:
        ts_values = df["timestamp"]
        if pd.api.types.is_numeric_dtype(ts_values):
            df.index = pd.Index(ts_values.astype("int64"))
        else:
            df.index = pd.DatetimeIndex(pd.to_datetime(ts_values))
        df = df.drop(columns=["timestamp"])

    missing = [c for c in PRICE_COLUMNS if c not in df.columns]
    if missing:
        raise NormaliseError(f"history frame lacks columns: {', '.join(missing)}")

    out = pd.DataFrame({"ts": _epoch_seconds(df.index).to_numpy()})
    for column in PRICE_COLUMNS:
        out[column] = pd.to_numeric(df[column], errors="coerce").to_numpy(dtype="float64")
    for column in OPTIONAL_COLUMNS:
        if column in df.columns:
            values = pd.to_numeric(df[column], errors="coerce").fillna(0.0)
            out[column] = values.to_numpy(dtype="float64")
        else:
            out[column] = 0.0

    # A bar without a full OHLC set cannot be drawn; drop it rather than
    # storing NaN that would poison later aggregation.
    bad = out[list(PRICE_COLUMNS)].isna().any(axis=1)
    if bad.any():
        logger.warning("Dropped %d history rows with missing prices", int(bad.sum()))
        out = out[~bad]

    out = out.sort_values("ts", kind="stable").drop_duplicates("ts", keep="first")
    return [_row(record) for record in out.to_dict("records")]


def _row(record: dict[str, Any]) -> BarRow:
    return BarRow(
        ts=int(record["ts"]),
        open=float(record["open"]),
        high=float(record["high"]),
        low=float(record["low"]),
        close=float(record["close"]),
        volume=_finite(record["volume"]),
        oi=_finite(record["oi"]),
    )


def _finite(value: Any) -> float:
    number = float(value)
    return number if math.isfinite(number) else 0.0


def rows_in_range(rows: Iterable[BarRow], start_ts: int, end_ts: int) -> list[BarRow]:
    """Rows with start_ts <= ts <= end_ts (brokers sometimes overshoot a range)."""
    return [row for row in rows if start_ts <= row["ts"] <= end_ts]
