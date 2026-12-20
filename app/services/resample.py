"""Build W and M bars from D bars.

Rules (docs/phase0-research.md, section d, step 10):
- W is the Monday to Friday trading week; M is the calendar month. Periods
  are taken from IST dates, the trading dates OpenAlgo uses.
- Each period is stamped at its first trading day: the ts of its first D bar,
  so W and M bars line up with D bars on a chart.
- Open first, high max, low min, close last, volume sum, oi last.
- The last period is flagged incomplete while it is still running.

Days come from the bars themselves, never from a holiday calendar, so a
week with a holiday simply has four D bars.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Final, Literal

import pandas as pd

from app.adapters.openalgo.exchanges import IST
from app.db.repositories.ohlcv import BarRow

ResampleRule = Literal["W", "M"]
RULES: Final[tuple[str, ...]] = ("W", "M")

FRIDAY: Final = 4
SUNDAY: Final = 6


class ResampledRow(BarRow):
    complete: bool


def period_start(day: date, rule: ResampleRule) -> date:
    if rule == "W":
        return day - timedelta(days=day.weekday())
    if rule == "M":
        return day.replace(day=1)
    raise ValueError(f"unsupported resample rule: {rule!r}")


def period_end(day: date, rule: ResampleRule, *, week_last_weekday: int = SUNDAY) -> date:
    """Last calendar day of the period holding ``day``.

    For W the default is Sunday so the period covers every date that maps to
    the week; pass FRIDAY to ask when an exchange's trading week is over.
    """
    start = period_start(day, rule)
    if rule == "W":
        return start + timedelta(days=week_last_weekday)
    next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return next_month - timedelta(days=1)


def resample_daily(
    rows: Sequence[BarRow],
    rule: ResampleRule,
    *,
    today: date,
    week_last_weekday: int = FRIDAY,
) -> list[ResampledRow]:
    """Aggregate D ``rows`` into W or M rows, oldest first.

    ``today`` is the current IST date; the last period is incomplete when
    its trading period has not ended before today. ``week_last_weekday`` is
    FRIDAY for exchanges with a Monday to Friday week and SUNDAY for CRYPTO.
    """
    if rule not in RULES:
        raise ValueError(f"unsupported resample rule: {rule!r}")
    if not rows:
        return []

    df = pd.DataFrame.from_records(list(rows), columns=list(BarRow.__annotations__))
    df = df.sort_values("ts", kind="stable").drop_duplicates("ts", keep="last")
    days = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert(IST).dt.date
    df["period"] = [period_start(d, rule) for d in days]

    grouped = df.groupby("period", sort=True).agg(
        ts=("ts", "first"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        oi=("oi", "last"),
    )

    out: list[ResampledRow] = []
    for record in grouped.to_dict("records"):
        out.append(
            ResampledRow(
                ts=int(record["ts"]),
                open=float(record["open"]),
                high=float(record["high"]),
                low=float(record["low"]),
                close=float(record["close"]),
                volume=float(record["volume"]),
                oi=float(record["oi"]),
                complete=True,
            )
        )
    if out:
        ends = period_end(grouped.index[-1], rule, week_last_weekday=week_last_weekday)
        out[-1]["complete"] = ends < today
    return out
