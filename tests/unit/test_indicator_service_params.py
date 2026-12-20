"""Parameter validation, series references and output mapping (no data fetch)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from app.services import indicator_compute
from app.services.indicator_catalog import IndicatorCatalog, build_catalog, synthetic_frame
from app.services.indicator_compute import IndicatorComputeError, name_outputs, to_json_values
from app.services.indicator_params import (
    MAX_REF_DEPTH,
    IndicatorParamError,
    IndicatorUnavailableError,
    ResolvedSpec,
    SeriesInput,
    UnknownIndicatorError,
    parse_series_ref,
    validate_params,
)


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


def resolve(catalog: IndicatorCatalog, name: str, params: dict[str, Any] | None) -> ResolvedSpec:
    return validate_params(catalog.get(name), params, catalog.get)


# Scalars.


def test_defaults_fill_in_and_warmup_is_sized(catalog: IndicatorCatalog) -> None:
    resolved = resolve(catalog, "rsi", None)
    assert resolved.values["period"] == 14
    assert resolved.values["source"] == SeriesInput(column="close")
    assert resolved.warmup == 84
    assert resolve(catalog, "rsi", {"period": 7}).warmup == 42


@pytest.mark.parametrize("value", [21, 21.0, "21", " 21 ", "21.0"])
def test_int_params_accept_whole_numbers_in_any_shape(
    catalog: IndicatorCatalog, value: Any
) -> None:
    resolved = resolve(catalog, "rsi", {"period": value})
    assert resolved.values["period"] == 21 and type(resolved.values["period"]) is int


@pytest.mark.parametrize("value", [21.5, "abc", True, None, "", [21]])
def test_int_params_reject_other_values(catalog: IndicatorCatalog, value: Any) -> None:
    with pytest.raises(IndicatorParamError, match=r"rsi\.period"):
        resolve(catalog, "rsi", {"period": value})


@pytest.mark.parametrize("value", [0, -1, 1001])
def test_int_params_are_bounded(catalog: IndicatorCatalog, value: int) -> None:
    with pytest.raises(IndicatorParamError, match="must be at"):
        resolve(catalog, "rsi", {"period": value})


def test_float_params_coerce_and_check_bounds(catalog: IndicatorCatalog) -> None:
    resolved = resolve(catalog, "bbands", {"std_dev": "2.5", "period": 10})
    assert resolved.values["std_dev"] == 2.5 and type(resolved.values["std_dev"]) is float
    assert resolve(catalog, "bbands", {"std_dev": 3}).values["std_dev"] == 3.0
    with pytest.raises(IndicatorParamError, match="at most"):
        resolve(catalog, "bbands", {"std_dev": 50})
    with pytest.raises(IndicatorParamError, match="finite"):
        resolve(catalog, "bbands", {"std_dev": float("nan")})


@pytest.mark.parametrize(
    ("value", "expected"), [(True, True), ("true", True), ("off", False), (0, False)]
)
def test_bool_params(catalog: IndicatorCatalog, value: Any, expected: bool) -> None:
    assert resolve(catalog, "psar", {"return_trend": value}).values["return_trend"] is expected


def test_bool_params_reject_junk(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="true or false"):
        resolve(catalog, "psar", {"return_trend": "maybe"})


def test_enums_match_case_insensitively_and_return_the_sdk_spelling(
    catalog: IndicatorCatalog,
) -> None:
    assert resolve(catalog, "vwap", {"anchor": "week"}).values["anchor"] == "Week"
    assert resolve(catalog, "po", {"ma_type": "ema"}).values["ma_type"] == "EMA"
    with pytest.raises(IndicatorParamError, match="must be one of"):
        resolve(catalog, "vwap", {"anchor": "Fortnight"})


def test_nullable_enum_accepts_empty(catalog: IndicatorCatalog) -> None:
    assert resolve(catalog, "vwap", {"anchor": ""}).values["anchor"] is None
    assert resolve(catalog, "pivot_points", {"anchor": None}).values["anchor"] is None
    with pytest.raises(IndicatorParamError, match="must not be empty"):
        resolve(catalog, "po", {"ma_type": ""})


def test_unknown_params_are_rejected_with_the_allowed_list(catalog: IndicatorCatalog) -> None:
    with pytest.raises(
        IndicatorParamError, match=r"unknown parameter perod \(allowed: source, period\)"
    ):
        resolve(catalog, "rsi", {"perod": 14})
    with pytest.raises(IndicatorParamError, match="unknown parameter"):
        resolve(catalog, "true_range", {"period": 3})


def test_required_params_must_be_given(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="sma: period is required; for example 20"):
        resolve(catalog, "sma", {})
    assert resolve(catalog, "sma", {"period": 20}).warmup == 19


def test_unknown_and_unavailable_indicators(catalog: IndicatorCatalog) -> None:
    with pytest.raises(UnknownIndicatorError):
        catalog.get("not_an_indicator")
    broken = catalog.get("rsi").with_status(
        available=False, reason="all NaN", warmup_default=0, measured_warmup=None
    )
    with pytest.raises(IndicatorUnavailableError, match="all NaN"):
        validate_params(broken, {}, catalog.get)


def test_second_symbol_is_required_and_normalised(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="symbol2 is required"):
        resolve(catalog, "correlation", {})
    resolved = resolve(catalog, "beta", {"symbol2": "nifty", "exchange2": "nse_index"})
    assert resolved.values["symbol2"] == "NIFTY" and resolved.values["exchange2"] == "NSE_INDEX"
    assert resolve(catalog, "beta", {"symbol2": "NIFTY"}).values["exchange2"] is None
    with pytest.raises(IndicatorParamError, match="exchange"):
        resolve(catalog, "beta", {"symbol2": "NIFTY", "exchange2": "MOON"})


# Series references.


def test_series_ref_column_and_expression_forms(catalog: IndicatorCatalog) -> None:
    resolved = resolve(catalog, "crossover", {"series1": "HL2", "series2": "ema(period=21)"})
    assert resolved.values["series1"] == SeriesInput(column="hl2")
    nested = resolved.values["series2"]
    assert nested.spec.spec.name == "ema" and nested.spec.values["period"] == 21
    assert nested.output == "ema"
    # Own warm-up (1) plus the nested EMA's (84).
    assert resolved.warmup == 1 + 84
    assert resolved.public_params()["series2"] == "ema(source=close, period=21).ema"


def test_series_ref_output_selection_and_nesting(catalog: IndicatorCatalog) -> None:
    resolved = resolve(
        catalog,
        "valuewhen",
        {
            "expr": "crossover(series1=macd(fast_period=8).macd_line, series2=macd().signal_line)",
            "array": {"indicator": "bbands", "params": {"period": 10}, "output": "upper_band"},
        },
    )
    assert resolved.values["array"].output == "upper_band"
    assert resolved.values["expr"].spec.values["series1"].spec.values["fast_period"] == 8


def test_series_ref_errors(catalog: IndicatorCatalog) -> None:
    with pytest.raises(IndicatorParamError, match="several outputs"):
        resolve(catalog, "crossover", {"series1": "close", "series2": "macd()"})
    with pytest.raises(IndicatorParamError, match="no output 'nope'"):
        resolve(catalog, "crossover", {"series1": "close", "series2": "macd().nope"})
    with pytest.raises(UnknownIndicatorError):
        resolve(catalog, "crossover", {"series1": "close", "series2": "zzz(period=3)"})
    with pytest.raises(IndicatorParamError, match="cannot be nested"):
        resolve(catalog, "crossover", {"series1": "close", "series2": "correlation(symbol2=X)"})
    with pytest.raises(IndicatorParamError, match=r"cannot parse|expected"):
        resolve(catalog, "crossover", {"series1": "close", "series2": "sma(period=20"})
    with pytest.raises(IndicatorParamError, match="unknown column"):
        resolve(catalog, "crossover", {"series1": {"column": "vwap"}, "series2": "close"})
    with pytest.raises(IndicatorParamError, match="period"):
        resolve(catalog, "crossover", {"series1": "close", "series2": "sma(period=0)"})


def test_series_refs_nest_only_so_deep(catalog: IndicatorCatalog) -> None:
    expr = "close"
    for _ in range(MAX_REF_DEPTH):
        expr = f"sma(source={expr}, period=3)"
    resolve(catalog, "rsi", {"source": expr})  # exactly the limit
    with pytest.raises(IndicatorParamError, match="nest at most"):
        resolve(catalog, "rsi", {"source": f"sma(source={expr}, period=3)"})


def test_parse_series_ref_values() -> None:
    ref = parse_series_ref("x", "vwap(anchor=Week, source='hl2', stdev_mult_1=1.5, x=true, y=null)")
    assert ref == {
        "indicator": "vwap",
        "params": {"anchor": "Week", "source": "hl2", "stdev_mult_1": 1.5, "x": True, "y": None},
        "output": None,
    }
    assert parse_series_ref("x", " Close ") == {"column": "close"}
    with pytest.raises(IndicatorParamError, match="too long"):
        parse_series_ref("x", "sma(" + "a=1," * 200 + ")")
    with pytest.raises(IndicatorParamError, match="given twice"):
        parse_series_ref("x", "sma(period=1, period=2)")


# Output mapping.


def test_single_output_is_named(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(80)
    out = indicator_compute.run(resolve(catalog, "sma", {"period": 5}), frame)
    assert list(out) == ["sma"] and out["sma"].shape == (80,)


def test_tuple_outputs_are_named_in_order(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(80)
    out = indicator_compute.run(resolve(catalog, "bbands", {"period": 5}), frame)
    assert list(out) == ["upper_band", "middle_band", "lower_band"]
    assert np.nanmin(out["upper_band"] - out["lower_band"]) >= 0


def test_conditional_outputs_follow_the_parameter(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(80)
    assert list(indicator_compute.run(resolve(catalog, "psar", None), frame)) == ["psar"]
    both = indicator_compute.run(resolve(catalog, "psar", {"return_trend": True}), frame)
    assert list(both) == ["psar", "trend"]
    obv = indicator_compute.run(
        resolve(catalog, "obv_smoothed", {"ma_type": "SMA + Bollinger Bands"}), frame
    )
    assert list(obv) == ["obv_smoothed", "bb_upper", "bb_lower"]


def test_wrong_arity_from_the_sdk_is_an_error(catalog: IndicatorCatalog) -> None:
    resolved = resolve(catalog, "bbands", None)
    with pytest.raises(IndicatorComputeError, match="returned 1 series, expected 3"):
        name_outputs(resolved, np.zeros(5), 5)


def test_boolean_outputs_stay_boolean(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(120)
    out = indicator_compute.run(resolve(catalog, "fractals", None), frame)
    assert out["fractal_up"].dtype == bool and out["fractal_up"].any()
    values = to_json_values(out["fractal_down"])
    assert set(values) <= {True, False} and all(type(v) is bool for v in values)


def test_nan_becomes_none() -> None:
    assert to_json_values(np.array([np.nan, 1.5, np.inf, -np.inf, 2.0])) == [
        None,
        1.5,
        None,
        None,
        2.0,
    ]


def test_source_param_and_nested_series_change_the_input(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(80)
    on_high = indicator_compute.run(resolve(catalog, "sma", {"period": 5, "source": "high"}), frame)
    expected = frame["high"].rolling(5).mean().to_numpy()
    np.testing.assert_allclose(on_high["sma"][4:], expected[4:])
    hl2 = indicator_compute.run(resolve(catalog, "medprice", None), frame)["medprice"]
    via_ref = indicator_compute.run(resolve(catalog, "sma", {"period": 1, "source": "hl2"}), frame)
    np.testing.assert_allclose(via_ref["sma"], hl2)


def test_sdk_refusal_becomes_compute_error(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(30)
    with pytest.raises(IndicatorComputeError, match="sma"):
        indicator_compute.run(resolve(catalog, "sma", {"period": 500}), frame)


def test_two_series_indicator_aligns_by_time(catalog: IndicatorCatalog) -> None:
    frame = synthetic_frame(60)
    second = frame["close"].iloc[5:] * 2.0  # starts five bars later
    out = indicator_compute.run(
        resolve(catalog, "correlation", {"symbol2": "X", "period": 5}), frame, second=second
    )
    corr = out["correlation"]
    assert corr.shape == (60,)
    assert np.isnan(corr[:9]).all()  # 5 missing bars, then a 5-bar window
    np.testing.assert_allclose(corr[9:], 1.0, atol=1e-9)
    with pytest.raises(IndicatorComputeError, match="second symbol"):
        indicator_compute.run(resolve(catalog, "correlation", {"symbol2": "X"}), frame)
