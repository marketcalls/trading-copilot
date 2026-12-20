"""Indicator guards added after the Phase 2 review (findings 8 to 16).

Pure catalogue, parameter and compute checks plus the service on a stubbed
get_bars. No network.
"""

from __future__ import annotations

import asyncio
import random
import warnings
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.api.routes.indicators import PARAM_PREFIX, form_params_to_values
from app.services import indicator_compute
from app.services.indicator_catalog import IndicatorCatalog, build_catalog, synthetic_frame
from app.services.indicator_compute import IndicatorComputeError
from app.services.indicator_params import IndicatorError, IndicatorParamError, validate_params
from app.services.indicator_service import IndicatorService
from tests.fixtures.indicator_fakes import FakeOhlcv

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


def resolve(catalog: IndicatorCatalog, name: str, params: dict[str, Any]) -> Any:
    return validate_params(catalog.get(name), params, catalog.get)


# Findings 9 and 15: every SDK exception becomes a compute_error.


def test_volosc_on_zero_volume_is_a_compute_error(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(120)
    frame["volume"] = 0.0  # index bars carry no volume
    with pytest.raises(IndicatorComputeError, match="volosc"):
        indicator_compute.run(resolve(catalog, "volosc", {}), frame)


def test_any_sdk_exception_is_wrapped(catalog: IndicatorCatalog) -> None:
    class Exploding:
        def sma(self, **_kwargs: Any) -> Any:
            raise LookupError("vendor table missing")

    with pytest.raises(IndicatorComputeError, match="sma: vendor table missing"):
        frame = synthetic_frame(50)
        indicator_compute.run(resolve(catalog, "sma", {"period": 5}), frame, ta_obj=Exploding())


def test_batch_reports_the_refusal_on_that_item_only(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = [dict(bar, volume=0) for bar in _daily(200)]
    service = IndicatorService(FakeOhlcv(bars), catalog, clock=lambda: _after(bars))
    result = asyncio.run(
        service.compute_indicators_batch(
            db,
            "NIFTY",
            "NSE_INDEX",
            "D",
            [{"name": "volosc"}, {"name": "rsi"}],
            bars=20,
        )
    )
    volosc, rsi = result["results"]
    assert volosc["error"]["error_type"] == "compute_error" and volosc["outputs"] == {}
    assert "error" not in rsi and len(rsi["outputs"]["rsi"]) == 20


# Finding 10: warm-up expressions cover every contributing length.

# Outputs that look ahead or depend on the data, so leading NaN past the
# warm-up is expected: the lagging span is displaced backwards, valuewhen is
# empty until its condition first fires.
_DATA_DEPENDENT = {("ichimoku", "lagging_span"), ("valuewhen", "valuewhen")}
# Pairs the SDK rejects outright (fast must be below slow); that is a
# compute_error, not a warm-up problem.
_SDK_REJECTS = ("must be less than",)


def test_fuzzed_params_have_finite_values_after_the_warmup(catalog: IndicatorCatalog) -> None:
    rng = random.Random(20261220)
    violations: list[str] = []
    for name, spec in catalog.specs.items():
        if spec.needs_second_series or not spec.available:
            continue
        for run in range(6):
            raw: dict[str, Any] = {}
            for param in spec.params:
                if param.type == "int" and param.minimum is not None:
                    top = int(min(param.maximum or 80, max(80, param.minimum)))
                    value = rng.randint(int(param.minimum), top)
                    if param.multiple_of:
                        value = max(int(param.minimum), value - value % param.multiple_of)
                    raw[param.name] = value
                elif param.required and param.suggested is not None:
                    raw[param.name] = param.suggested
            resolved = validate_params(spec, raw, catalog.get)
            frame = synthetic_frame(resolved.warmup + 80, seed=run)
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    outputs = indicator_compute.run(resolved, frame)
            except IndicatorComputeError as exc:
                if any(text in str(exc) for text in _SDK_REJECTS):
                    continue
                violations.append(f"{name} {raw}: {exc}")
                continue
            for output, values in outputs.items():
                if values.dtype == bool or (name, output) in _DATA_DEPENDENT:
                    continue
                missing = int((~np.isfinite(values[resolved.warmup :])).sum())
                if missing:
                    violations.append(f"{name}.{output} {raw}: {missing} NaN after warm-up")
    assert violations == []


def test_review_examples_are_sized_by_every_length(catalog: IndicatorCatalog) -> None:
    kst = resolve(
        catalog,
        "kst",
        {"roclen1": 60, "smalen1": 53, "roclen4": 20, "smalen4": 8, "siglen": 20},
    )
    assert kst.warmup == 60 + 53 + 20
    outputs = indicator_compute.run(kst, synthetic_frame(kst.warmup + 80))
    assert all(np.isfinite(v[kst.warmup :]).all() for v in outputs.values())
    uo = resolve(catalog, "uo_oscillator", {"period1": 59, "period2": 9, "period3": 21})
    assert uo.warmup == 59
    assert resolve(catalog, "awesome_oscillator", {"fast_period": 40, "slow_period": 5}).warmup
    assert resolve(catalog, "po", {"fast_period": 40, "slow_period": 5}).warmup == 160


# Finding 11: an enum option wins over the empty-value words.


def test_obv_smoothed_none_option_is_a_value(catalog: IndicatorCatalog) -> None:
    resolved = resolve(catalog, "obv_smoothed", {"ma_type": "None"})
    assert resolved.values["ma_type"] == "None"
    assert resolve(catalog, "obv_smoothed", {"ma_type": "none"}).values["ma_type"] == "None"
    # vwap has no "None" option, so the empty words still mean no anchor.
    assert resolve(catalog, "vwap", {"anchor": "none"}).values["anchor"] is None


# Finding 12: "(none)" on a nullable choice with a non-None default.


def test_form_sends_none_for_a_cleared_nullable_choice(catalog: IndicatorCatalog) -> None:
    fields = {
        f"{PARAM_PREFIX}anchor": "",
        f"{PARAM_PREFIX}stdev_mult_1": "",
        f"{PARAM_PREFIX}source": "hl2",
        "symbol": "RELIANCE",
    }
    params = form_params_to_values(fields, catalog.get("vwap"))
    assert params == {"anchor": None, "source": "hl2"}
    assert resolve(catalog, "vwap", params).values["anchor"] is None
    assert form_params_to_values(fields, None) == {"source": "hl2"}


# Finding 13: case carries meaning in m and M tokens.


def test_anchor_tokens_are_matched_exactly(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="did you mean Month or 1m"):
        resolve(catalog, "vwap", {"anchor": "1M"})
    with pytest.raises(IndicatorParamError, match="3M"):
        resolve(catalog, "pivot_points", {"anchor": "3m"})
    assert resolve(catalog, "vwap", {"anchor": "1m"}).values["anchor"] == "1m"
    assert resolve(catalog, "vwap", {"anchor": "6M"}).values["anchor"] == "6M"
    assert resolve(catalog, "vwap", {"anchor": "month"}).values["anchor"] == "Month"
    assert resolve(catalog, "vwap", {"anchor": "1h"}).values["anchor"] == "1H"
    assert resolve(catalog, "po", {"ma_type": "ema"}).values["ma_type"] == "EMA"


# Finding 14: bounds the SDK can use.


def test_bounds_match_what_the_sdk_accepts(catalog: IndicatorCatalog) -> None:
    for name, param in (("hma", "period"), ("fractals", "periods"), ("chop", "period")):
        with pytest.raises(IndicatorParamError, match="at least 2"):
            resolve(catalog, name, {param: 1})
    with pytest.raises(IndicatorParamError, match="multiple of 2"):
        resolve(catalog, "frama", {"period": 25})
    frama = catalog.get("frama").param("period")
    assert frama is not None and frama.to_dict()["multiple_of"] == 2
    assert resolve(catalog, "frama", {"period": 26}).values["period"] == 26
    assert catalog.get("ultimate_oscillator").category == "oscillators"
    assert catalog.get("uo_oscillator").category == "oscillators"
    assert catalog.problems == []


# Finding 16: oversized numbers are parameter errors, never 500s.


def test_oversized_numbers_are_parameter_errors(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="too many digits"):
        resolve(catalog, "rsi", {"source": "sma(period=" + "9" * 320 + ")"})
    with pytest.raises(IndicatorParamError, match="too many digits"):
        resolve(catalog, "rsi", {"period": "9" * 4400})
    with pytest.raises(IndicatorParamError, match="finite"):
        resolve(catalog, "bbands", {"source": "sma(period=20)", "std_dev": "1e400"})
    with pytest.raises(IndicatorParamError, match="finite"):
        resolve(catalog, "rsi", {"source": "ema(period=1e400)"})
    with pytest.raises(IndicatorError):
        resolve(catalog, "rsi", {"period": 10**400})


# Finding 8: anchored vwap and pivot_points warm up whole periods.


def _intraday(sessions: int, step_min: int = 5, start: date = date(2026, 9, 7)) -> list[dict]:
    """Weekday NSE sessions of ``step_min`` bars, 09:15 to 15:30, with a price path."""
    bars: list[dict[str, Any]] = []
    day, done, rng = start, 0, np.random.default_rng(7)
    price = 1000.0
    while done < sessions:
        if day.weekday() < 5:
            cursor = datetime.combine(day, time(9, 15), tzinfo=IST)
            close = datetime.combine(day, time(15, 30), tzinfo=IST)
            while cursor < close:
                move = float(rng.normal(0, 2))
                price += move
                bars.append(
                    {
                        "time": int(cursor.timestamp()),
                        "open": price - move,
                        "high": price + 1.5,
                        "low": price - 1.5,
                        "close": price,
                        "volume": float(rng.integers(100, 1000)),
                        "oi": 0.0,
                    }
                )
                cursor += timedelta(minutes=step_min)
            done += 1
        day += timedelta(days=1)
    return bars


def _daily(count: int) -> list[dict[str, Any]]:
    from tests.fixtures.indicator_fakes import daily_bars

    return daily_bars(count)


def _after(bars: list[dict[str, Any]]) -> datetime:
    return datetime.fromtimestamp(bars[-1]["time"], tz=UTC) + timedelta(minutes=5)


def _reference(catalog: IndicatorCatalog, name: str, params: dict, bars: list[dict]) -> Any:
    resolved = resolve(catalog, name, params)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return indicator_compute.run(resolved, indicator_compute.build_frame(bars))


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("vwap", {}),
        ("vwap", {"anchor": "Week"}),
        ("pivot_points", {"anchor": "D"}),
    ],
)
def test_anchored_values_match_the_full_history(
    db: Session, catalog: IndicatorCatalog, name: str, params: dict
) -> None:
    bars = _intraday(15)
    service = IndicatorService(FakeOhlcv(bars), catalog, clock=lambda: _after(bars))
    result = asyncio.run(
        service.compute_indicator(db, "RELIANCE", "NSE", "5m", name, params, bars=100)
    )
    assert result["meta"]["warmup_satisfied"] is True
    full = _reference(catalog, name, params, bars)
    for output, values in result["outputs"].items():
        got = np.asarray([np.nan if v is None else v for v in values], dtype=float)
        np.testing.assert_allclose(got, full[output][-100:], equal_nan=True)
    expected_warmup = {"vwap": 76, "pivot_points": 151}[name]
    if params.get("anchor") == "Week":
        expected_warmup = 75 * 5 + 1
    assert result["meta"]["warmup"] == expected_warmup


def test_short_history_blanks_the_truncated_period(db: Session, catalog: IndicatorCatalog) -> None:
    bars = _intraday(3)[30:]  # starts inside a session
    service = IndicatorService(FakeOhlcv(bars), catalog, clock=lambda: _after(bars))
    result = asyncio.run(
        service.compute_indicator(db, "RELIANCE", "NSE", "5m", "vwap", {"anchor": "Week"})
    )
    assert result["meta"]["warmup_satisfied"] is False
    assert all(v is None for v in result["outputs"]["vwap"])
    session = asyncio.run(service.compute_indicator(db, "RELIANCE", "NSE", "5m", "vwap", {}))
    values = session["outputs"]["vwap"]
    assert session["meta"]["warmup_satisfied"] is False
    assert all(v is None for v in values[:45]) and all(v is not None for v in values[45:])
