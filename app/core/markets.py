"""Market reference data shared across the app.

The exchange list follows OpenAlgo's server-side VALID_EXCHANGES (see
docs/phase0-research.md, section b2), which is authoritative over the SDK
docstring. The interval list is exactly what the OpenAlgo history endpoint
accepts; anything else is rejected with HTTP 400 by the server.
"""

from __future__ import annotations

from typing import Final

EXCHANGES: Final[tuple[str, ...]] = (
    "NSE",
    "BSE",
    "NFO",
    "BFO",
    "CDS",
    "BCD",
    "MCX",
    "NSE_INDEX",
    "BSE_INDEX",
    "MCX_INDEX",
    "NCDEX",
    "CRYPTO",
)

# Codes as the SDK spells them (hourly is "1h"); display labels differ.
BROKER_INTERVALS: Final[tuple[str, ...]] = (
    "1s", "5s", "10s", "15s", "30s", "45s",
    "1m", "2m", "3m", "5m", "10m", "15m", "20m", "30m",
    "1h", "2h", "3h", "4h",
    "D", "W", "M", "Q", "Y",
)  # fmt: skip

# Q and Y only work with source="db" on the OpenAlgo side.
DB_ONLY_INTERVALS: Final[frozenset[str]] = frozenset({"Q", "Y"})

DEFAULT_TF_STACK: Final[tuple[str, ...]] = ("M", "W", "D", "1h")

TIMEFRAME_UNITS: Final[tuple[str, ...]] = (
    "second",
    "minute",
    "hour",
    "day",
    "week",
    "month",
    "quarter",
    "year",
)

TIMEFRAME_SOURCES: Final[tuple[str, ...]] = ("broker", "resampled", "custom")

_UNIT_BY_SUFFIX: Final[dict[str, str]] = {"s": "second", "m": "minute", "h": "hour"}
_CALENDAR_UNITS: Final[dict[str, str]] = {
    "D": "day",
    "W": "week",
    "M": "month",
    "Q": "quarter",
    "Y": "year",
}


def interval_unit(code: str) -> tuple[str, int]:
    """Split an interval code into (unit, multiplier): "15m" -> ("minute", 15).

    Calendar codes are single upper-case letters with an implied multiplier
    of one. Raises ValueError for anything else.
    """
    if code in _CALENDAR_UNITS:
        return _CALENDAR_UNITS[code], 1
    number, suffix = code[:-1], code[-1:]
    if suffix in _UNIT_BY_SUFFIX and number.isdigit() and int(number) > 0:
        return _UNIT_BY_SUFFIX[suffix], int(number)
    raise ValueError(f"unrecognised interval code: {code!r}")


def normalise_tf_code(code: str) -> str:
    """The one place that maps a typed timeframe to its code.

    Trims whitespace and turns the "1H" display spelling into the SDK code
    "1h". Validation (is the code known, allowed here) stays with the caller.
    """
    value = code.strip()
    if value.endswith("H") and value[:-1].isdigit():
        return value[:-1] + "h"
    return value


def interval_display(code: str) -> str:
    """UI label for an interval code: "1h" -> "1H", "15m" -> "15m", "D" -> "D"."""
    if code.endswith("h") and code[:-1].isdigit():
        return code[:-1] + "H"
    return code
