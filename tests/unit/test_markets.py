from __future__ import annotations

import pytest

from app.core.markets import BROKER_INTERVALS, EXCHANGES, interval_display, interval_unit


def test_exchanges_complete() -> None:
    assert set(EXCHANGES) == {
        "NSE", "BSE", "NFO", "BFO", "CDS", "BCD", "MCX",
        "NSE_INDEX", "BSE_INDEX", "MCX_INDEX", "NCDEX", "CRYPTO",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("code", "expected"),
    [("1s", ("second", 1)), ("15m", ("minute", 15)), ("1h", ("hour", 1)), ("M", ("month", 1))],
)
def test_interval_unit(code: str, expected: tuple[str, int]) -> None:
    assert interval_unit(code) == expected


def test_all_broker_intervals_parse() -> None:
    for code in BROKER_INTERVALS:
        interval_unit(code)


@pytest.mark.parametrize("code", ["", "0m", "1x", "h", "1H"])
def test_interval_unit_rejects(code: str) -> None:
    with pytest.raises(ValueError):
        interval_unit(code)


def test_display() -> None:
    assert interval_display("1h") == "1H"
    assert interval_display("15m") == "15m"
    assert interval_display("D") == "D"
