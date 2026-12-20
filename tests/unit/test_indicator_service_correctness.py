"""Spot checks of SDK results against values worked out by hand on a tiny series.

The app never implements these indicators; the SDK does. These tests pin the
conventions the catalogue documents (EMA seeded at the first bar, Wilder RSI
and ATR seeded with a simple mean, population standard deviation in the
bands, Pine-style supertrend direction) and prove the plumbing (column wiring,
output naming) on the path the service uses.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pytest

from app.services import indicator_compute
from app.services.indicator_catalog import IndicatorCatalog, build_catalog
from app.services.indicator_params import validate_params
from tests.fixtures.indicator_fakes import daily_bars

CLOSE = [10, 11, 12, 13, 12, 11, 12, 14, 15, 14]
HIGH = [10.5, 11.8, 12.4, 13.6, 13.0, 11.9, 12.5, 14.7, 15.4, 14.9]
LOW = [9.6, 10.4, 11.5, 12.2, 11.6, 10.7, 11.3, 12.6, 14.1, 13.5]
NAN = math.nan


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


def frame_of(close: list[float], high: list[float], low: list[float]) -> Any:
    times = [b["time"] for b in daily_bars(len(close))]
    rows = [
        {"time": t, "open": c, "high": h, "low": lo, "close": c, "volume": 1000, "oi": 0}
        for t, c, h, lo in zip(times, close, high, low, strict=True)
    ]
    return indicator_compute.build_frame(rows)


def compute(catalog: IndicatorCatalog, name: str, params: dict[str, Any]) -> dict[str, np.ndarray]:
    resolved = validate_params(catalog.get(name), params, catalog.get)
    return indicator_compute.run(resolved, frame_of(CLOSE, HIGH, LOW))


def close_to(actual: np.ndarray, expected: list[float], tol: float = 1e-5) -> None:
    np.testing.assert_allclose(actual, np.asarray(expected, dtype=float), atol=tol, equal_nan=True)


def test_sma_is_the_mean_of_the_window(catalog: IndicatorCatalog) -> None:
    # (10+11+12)/3 = 11, (11+12+13)/3 = 12, (12+13+12)/3 = 37/3 ...
    expected = [NAN, NAN, 11, 12, 37 / 3, 12, 35 / 3, 37 / 3, 41 / 3, 43 / 3]
    close_to(compute(catalog, "sma", {"period": 3})["sma"], expected)


def test_ema_is_seeded_at_the_first_bar(catalog: IndicatorCatalog) -> None:
    # alpha = 2 / (3 + 1) = 0.5: 10, 0.5*11 + 0.5*10 = 10.5, 0.5*12 + 0.5*10.5 = 11.25 ...
    expected = [
        10,
        10.5,
        11.25,
        12.125,
        12.0625,
        11.53125,
        11.765625,
        12.8828125,
        13.94140625,
        13.970703125,
    ]
    close_to(compute(catalog, "ema", {"period": 3})["ema"], expected)


def test_rsi_uses_wilder_smoothing(catalog: IndicatorCatalog) -> None:
    # Changes 1, 1, 1 give avg gain 1, avg loss 0: RSI 100 at bar 3. Then
    # gain = (1*2 + 0)/3, loss = (0*2 + 1)/3 -> RS 2 -> 66.667, and so on.
    expected = [
        NAN,
        NAN,
        NAN,
        100.0,
        66.666667,
        44.444444,
        62.962963,
        81.481481,
        86.531987,
        61.409797,
    ]
    close_to(compute(catalog, "rsi", {"period": 3})["rsi"], expected)


def test_atr_is_wilder_average_of_true_range(catalog: IndicatorCatalog) -> None:
    # TR = 0.9, 1.8, 1.4 -> ATR(3) at bar 2 = 4.1/3; then (prev*2 + TR)/3.
    expected = [NAN, NAN, 1.366667, 1.444444, 1.42963, 1.38642, 1.42428, 1.84952, 1.69968, 1.63312]
    close_to(compute(catalog, "atr", {"period": 3})["atr"], expected)
    close_to(
        compute(catalog, "true_range", {})["true_range"],
        [0.9, 1.8, 1.4, 1.6, 1.4, 1.3, 1.5, 2.7, 1.4, 1.5],
    )


def test_bbands_use_population_standard_deviation(catalog: IndicatorCatalog) -> None:
    out = compute(catalog, "bbands", {"period": 3, "std_dev": 2.0})
    # Window 10, 11, 12: mean 11, population std sqrt(2/3).
    spread = 2 * math.sqrt(2 / 3)
    assert out["middle_band"][2] == pytest.approx(11.0)
    assert out["upper_band"][2] == pytest.approx(11.0 + spread)
    assert out["lower_band"][2] == pytest.approx(11.0 - spread)
    # Window 13, 12, 11 (bars 3 to 5): mean 12, same spread.
    assert out["upper_band"][5] == pytest.approx(12.0 + spread)
    assert np.isnan(out["upper_band"][:2]).all()


def test_macd_lines_and_histogram(catalog: IndicatorCatalog) -> None:
    out = compute(catalog, "macd", {"fast_period": 2, "slow_period": 3, "signal_period": 2})
    # EMA(2) - EMA(3), both seeded at bar 0; signal = EMA(2) of that line.
    close_to(
        out["macd_line"],
        [
            0.0,
            0.166667,
            0.305556,
            0.393519,
            0.11034,
            -0.140303,
            0.031357,
            0.382848,
            0.480481,
            0.169926,
        ],
    )
    close_to(
        out["signal_line"],
        [
            0.0,
            0.111111,
            0.240741,
            0.342593,
            0.187757,
            -0.03095,
            0.010588,
            0.258762,
            0.406574,
            0.248809,
        ],
    )
    close_to(
        out["histogram"],
        [
            0.0,
            0.055556,
            0.064815,
            0.050926,
            -0.077418,
            -0.109354,
            0.020769,
            0.124087,
            0.073906,
            -0.078883,
        ],
    )


def _supertrend_by_hand(
    atr: list[float], multiplier: float, period: int
) -> tuple[list[float], list[float]]:
    """The textbook final-band recursion, on the ATR worked out above."""
    n = len(CLOSE)
    mid = [(h + lo) / 2 for h, lo in zip(HIGH, LOW, strict=True)]
    upper = [m + multiplier * a for m, a in zip(mid, atr, strict=True)]
    lower = [m - multiplier * a for m, a in zip(mid, atr, strict=True)]
    st, direction = [NAN] * n, [NAN] * n
    fu, fl = [NAN] * n, [NAN] * n
    first = period - 1
    fu[first], fl[first], st[first], direction[first] = (
        upper[first],
        lower[first],
        upper[first],
        1.0,
    )
    for i in range(first + 1, n):
        fl[i] = lower[i] if lower[i] > fl[i - 1] or CLOSE[i - 1] < fl[i - 1] else fl[i - 1]
        fu[i] = upper[i] if upper[i] < fu[i - 1] or CLOSE[i - 1] > fu[i - 1] else fu[i - 1]
        if st[i - 1] == fu[i - 1]:
            direction[i] = -1.0 if CLOSE[i] > fu[i] else 1.0
        else:
            direction[i] = 1.0 if CLOSE[i] < fl[i] else -1.0
        st[i] = fl[i] if direction[i] == -1.0 else fu[i]
    return st, direction


def test_supertrend_matches_the_band_recursion(catalog: IndicatorCatalog) -> None:
    atr = [NAN, NAN, 1.366667, 1.444444, 1.42963, 1.38642, 1.42428, 1.84952, 1.69968, 1.63312]
    expected_st, expected_dir = _supertrend_by_hand(atr, 1.0, 3)
    out = compute(catalog, "supertrend", {"period": 3, "multiplier": 1.0})
    close_to(out["supertrend"], expected_st, tol=1e-4)
    close_to(out["direction"], expected_dir)


def test_supertrend_direction_convention_on_a_rising_series(catalog: IndicatorCatalog) -> None:
    """-1 means up trend with the line below price (the note in the catalogue)."""
    close = [100.0 + 2 * i for i in range(40)]
    frame = frame_of(close, [c + 1 for c in close], [c - 1 for c in close])
    resolved = validate_params(catalog.get("supertrend"), {"period": 5}, catalog.get)
    out = indicator_compute.run(resolved, frame)
    assert out["direction"][-1] == -1.0
    assert out["supertrend"][-1] < close[-1]
