"""Input checks shared by the chart services: symbol, exchange, timeframe, versions."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final

from app.adapters.openalgo import exchanges
from app.core.markets import normalise_tf_code
from app.services.chart.errors import ChartValidationError
from app.services.timeframe_rules import TimeframeRuleError, parse_timeframe

_TF_CODE: Final = re.compile(r"^[A-Za-z0-9]{1,16}$")
MAX_VISIBLE_ON: Final = 16


def series_identity(symbol: Any, exchange: Any) -> tuple[str, str]:
    """Normalised (symbol, exchange), or ChartValidationError."""
    if not isinstance(symbol, str) or not isinstance(exchange, str):
        raise ChartValidationError("symbol and exchange are required")
    try:
        return exchanges.normalise_symbol(symbol), exchanges.normalise_exchange(exchange)
    except ValueError as exc:
        raise ChartValidationError(str(exc)) from exc


def timeframe_code(value: Any) -> str:
    """A timeframe code in its canonical spelling ("1H" -> "1h", "120m" -> "2h").

    Whether bars exist for it is decided by the OHLCV service; this only
    rejects text that cannot be a code at all.
    """
    if not isinstance(value, str) or not value.strip():
        raise ChartValidationError("timeframe is required")
    code = normalise_tf_code(value)
    if not _TF_CODE.match(code):
        raise ChartValidationError(f"invalid timeframe code: {value!r}")
    try:
        return parse_timeframe(code).code
    except TimeframeRuleError:
        return code


def visible_on_codes(value: Any) -> list[str] | None:
    """A visible_on list in canonical codes, duplicates dropped; None means every timeframe."""
    if value is None:
        return None
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        raise ChartValidationError("visible_on must be a list of timeframe codes or null")
    if len(value) > MAX_VISIBLE_ON:
        raise ChartValidationError(f"visible_on may list at most {MAX_VISIBLE_ON} timeframes")
    codes: list[str] = []
    for item in value:
        code = timeframe_code(item)
        if code not in codes:
            codes.append(code)
    return codes or None


def version_number(value: Any) -> int:
    """A client-supplied version: a non-negative whole number."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ChartValidationError("version must be a whole number")
    return value
