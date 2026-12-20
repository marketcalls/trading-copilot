"""The indicator catalogue covers the SDK exactly and agrees with its signatures."""

from __future__ import annotations

import copy
import inspect
from typing import Any

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.openalgo.indicators import library
from app.db.models import Indicator
from app.db.models.indicator import INDICATOR_CATEGORIES
from app.services import indicator_catalog
from app.services.indicator_catalog import (
    IndicatorCatalog,
    build_catalog,
    coverage_problems,
    load_meta,
    public_methods,
    sync_to_db,
)
from app.services.indicator_params import UnknownIndicatorError
from app.services.indicator_spec import (
    SOURCE_PARAM,
    WarmupExpressionError,
    evaluate_warmup,
    warmup_names,
)

TA = library()

# docs/phase0-research.md, section b2: 117 indicator methods in eight groups
# plus 11 helpers.
# The research tables, except that ultimate_oscillator is filed with its
# alias uo_oscillator under oscillators (the tables list it under volatility).
CATEGORY_COUNTS = {
    "trend": 20,
    "momentum": 14,
    "volatility": 20,
    "volume": 17,
    "oscillators": 21,
    "directional": 9,
    "statistics": 12,
    "price_transform": 4,
    "helpers": 11,
}
BOOL_OUTPUT_INDICATORS = {
    "fractals",
    "crossover",
    "crossunder",
    "cross",
    "exrem",
    "flip",
    "rising",
    "falling",
}
# valuewhen's warm-up depends on the data (NaN until expr has fired n times).
DATA_DEPENDENT_WARMUP = {"valuewhen"}


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


@pytest.fixture(scope="module")
def meta() -> dict[str, Any]:
    return load_meta()


# Coverage: the metadata and the SDK describe each other exactly.


def test_metadata_covers_every_public_sdk_method(meta: dict[str, Any]) -> None:
    assert coverage_problems(meta, TA) == []
    assert set(meta["indicators"]) == set(public_methods(TA))


def test_catalogue_has_every_method_and_no_problems(catalog: IndicatorCatalog) -> None:
    assert catalog.problems == []
    assert set(catalog.specs) == set(public_methods(TA))


def test_category_counts_follow_the_research_tables(catalog: IndicatorCatalog) -> None:
    counts = dict.fromkeys(CATEGORY_COUNTS, 0)
    for spec in catalog.specs.values():
        counts[spec.category] += 1
    assert counts == CATEGORY_COUNTS
    assert sum(counts.values()) == len(public_methods(TA))
    assert tuple(key for key, _ in catalog.categories) == INDICATOR_CATEGORIES


class _GrownTA:
    """The real library plus one method the metadata does not know."""

    def __getattr__(self, name: str) -> Any:
        return getattr(TA, name)

    def __dir__(self) -> list[str]:
        return [*dir(TA), "brand_new"]

    def brand_new(self, data: Any, period: int = 5) -> Any:
        return data


def test_sdk_gaining_a_method_is_reported(meta: dict[str, Any]) -> None:
    problems = coverage_problems(meta, _GrownTA())
    assert problems == ["ta.brand_new is not described in indicator_meta.json"]


def test_sdk_losing_a_method_is_reported(meta: dict[str, Any]) -> None:
    grown = copy.deepcopy(meta)
    grown["indicators"]["retired_indicator"] = copy.deepcopy(meta["indicators"]["sma"])
    problems = coverage_problems(grown, TA)
    assert problems == ["indicator_meta.json describes retired_indicator, which ta does not have"]


def test_unclassified_or_unknown_parameter_is_reported(meta: dict[str, Any]) -> None:
    broken = copy.deepcopy(meta)
    del broken["indicators"]["rsi"]["params"]["period"]
    broken["indicators"]["atr"]["params"]["typo"] = {"min": 1, "max": 5}
    problems = coverage_problems(broken, TA)
    assert "rsi: SDK argument period is not classified in the metadata" in problems
    assert "atr: metadata names typo, which the SDK signature lacks" in problems


def test_default_outside_bounds_is_reported(meta: dict[str, Any]) -> None:
    broken = copy.deepcopy(meta)
    broken["indicators"]["rsi"]["params"]["period"] = {"min": 20, "max": 30}
    assert "rsi.period: SDK default 14 is outside its bounds" in coverage_problems(broken, TA)


def test_metadata_must_not_override_sdk_defaults(meta: dict[str, Any]) -> None:
    broken = copy.deepcopy(meta)
    broken["indicators"]["rsi"]["params"]["period"]["default"] = 21
    problems = coverage_problems(broken, TA)
    assert "rsi.period: defaults come from the SDK; use suggested instead" in problems


# Signatures: defaults, order and types come from the SDK.


def _signature_params(name: str) -> dict[str, inspect.Parameter]:
    return dict(inspect.signature(getattr(TA, name)).parameters)


def test_param_defaults_match_the_sdk_signature(catalog: IndicatorCatalog) -> None:
    checked = 0
    for spec in catalog.specs.values():
        sig = _signature_params(spec.name)
        for param in spec.params:
            if not param.sdk_arg:
                continue
            expected = sig[param.name].default
            if expected is inspect.Parameter.empty:
                assert param.required, (spec.name, param.name)
                assert param.default is None
            else:
                assert not param.required, (spec.name, param.name)
                assert param.default == expected, (spec.name, param.name)
                assert type(param.default) is type(expected), (spec.name, param.name)
            checked += 1
    assert checked >= 200  # a sanity floor: 230 SDK parameters on openalgo 2.4.1


def test_params_keep_sdk_order_and_every_argument_is_accounted_for(
    catalog: IndicatorCatalog,
) -> None:
    for spec in catalog.specs.values():
        sig = list(_signature_params(spec.name))
        sdk_params = [p.name for p in spec.params if p.sdk_arg]
        assert sdk_params == [name for name in sig if name in sdk_params], spec.name
        accounted = {arg for arg, _ in spec.inputs} | set(sdk_params) | set(spec.omitted)
        assert accounted == set(sig), spec.name


def test_numeric_params_have_bounds_and_enums_contain_their_default(
    catalog: IndicatorCatalog,
) -> None:
    for spec in catalog.specs.values():
        for p in spec.params:
            if p.type in ("int", "float"):
                assert p.minimum is not None and p.maximum is not None, (spec.name, p.name)
                assert p.minimum < p.maximum
                initial = p.initial
                assert initial is not None, (spec.name, p.name)
                assert p.minimum <= initial <= p.maximum, (spec.name, p.name)
            if p.enum is not None:
                assert p.default in p.enum or (p.default is None and p.nullable)


def test_required_params_have_a_suggestion(catalog: IndicatorCatalog) -> None:
    for spec in catalog.specs.values():
        for p in spec.params:
            if p.required and p.sdk_arg:
                assert p.suggested is not None, (spec.name, p.name)


def test_close_only_indicators_get_a_source_param(catalog: IndicatorCatalog) -> None:
    rsi = catalog.get("rsi")
    assert rsi.params[0].name == SOURCE_PARAM and rsi.params[0].default == "close"
    assert rsi.source_arg == "data"
    assert catalog.get("atr").param(SOURCE_PARAM) is None  # HLC: no single source
    assert catalog.get("hv").source_arg == "close"


def test_second_series_indicators_take_a_second_symbol(catalog: IndicatorCatalog) -> None:
    for name in ("correlation", "beta"):
        spec = catalog.get(name)
        assert spec.needs_second_series
        assert spec.param("symbol2") is not None and spec.param("symbol2").required  # type: ignore[union-attr]
        assert spec.param("exchange2") is not None and spec.param("exchange2").nullable  # type: ignore[union-attr]
    assert sum(1 for s in catalog.specs.values() if s.needs_second_series) == 2


# Outputs and plotting.


def test_outputs_are_unique_and_boolean_ones_are_markers(catalog: IndicatorCatalog) -> None:
    for spec in catalog.specs.values():
        names = [o.name for o in spec.outputs]
        assert names and len(names) == len(set(names)), spec.name
        assert spec.plot in ("overlay", "pane")
        bools = [o for o in spec.outputs if o.type == "bool"]
        if spec.name in BOOL_OUTPUT_INDICATORS:
            assert bools == list(spec.outputs) and all(o.style == "markers" for o in bools)
        else:
            assert bools == [], spec.name


def test_known_output_orders(catalog: IndicatorCatalog) -> None:
    assert [o.name for o in catalog.get("adx").outputs] == ["plus_di", "minus_di", "adx"]
    assert [o.name for o in catalog.get("macd").outputs] == [
        "macd_line",
        "signal_line",
        "histogram",
    ]
    assert [o.name for o in catalog.get("supertrend").outputs] == ["supertrend", "direction"]
    assert catalog.get("fractals").plot == "overlay"
    assert catalog.get("rsi").plot == "pane" and catalog.get("bbands").plot == "overlay"
    assert catalog.get("uo_oscillator").alias_of == "ultimate_oscillator"


def test_output_arity_matches_the_sdk_on_synthetic_data(catalog: IndicatorCatalog) -> None:
    """Every available indicator returned exactly its named outputs in the self-test."""
    for spec in catalog.specs.values():
        if spec.available:
            assert spec.measured_warmup is not None, spec.name


# Availability: decided by the self-test, not hard-coded.


class _BrokenTA:
    """The real library with rsi returning all-NaN and atr raising."""

    def __getattr__(self, name: str) -> Any:
        return getattr(TA, name)

    def __dir__(self) -> list[str]:
        return dir(TA)

    def rsi(self, data: Any, period: int = 14) -> Any:
        return np.full(len(data), np.nan)

    def atr(self, high: Any, low: Any, close: Any, period: int = 14) -> Any:
        raise ValueError("kaboom")


def test_self_test_marks_all_nan_and_failing_indicators_unavailable() -> None:
    broken = build_catalog(ta_obj=_BrokenTA())
    rsi, atr = broken.get("rsi"), broken.get("atr")
    assert not rsi.available and "all NaN" in (rsi.unavailable_reason or "")
    assert not atr.available and "kaboom" in (atr.unavailable_reason or "")
    assert broken.get("sma").available


def test_availability_on_this_build_matches_real_behaviour(catalog: IndicatorCatalog) -> None:
    """vi and ulcerindex were all-NaN on an older build; whatever this build does decides."""
    frame = indicator_catalog.synthetic_frame()
    vi_plus, _vi_minus = TA.vi(frame["high"], frame["low"], frame["close"])
    assert catalog.get("vi").available == bool(np.isfinite(np.asarray(vi_plus)).any())
    ulcer = TA.ulcerindex(frame["close"])
    assert catalog.get("ulcerindex").available == bool(np.isfinite(np.asarray(ulcer)).any())


# Warm-up.


def test_warmup_expressions_cover_the_measured_first_value(catalog: IndicatorCatalog) -> None:
    for spec in catalog.specs.values():
        if spec.name in DATA_DEPENDENT_WARMUP or not spec.available:
            continue
        assert spec.measured_warmup is not None
        assert spec.measured_warmup <= spec.warmup_default, (
            spec.name,
            spec.measured_warmup,
            spec.warmup_default,
        )


def test_warmup_follows_parameters(catalog: IndicatorCatalog) -> None:
    assert evaluate_warmup(catalog.get("sma").warmup, {"period": 50}) == 49
    assert evaluate_warmup(catalog.get("beta").warmup, {"period": 252}) == 253
    assert catalog.get("lrslope").warmup_default == 101


def test_warmup_evaluator_arithmetic_and_functions() -> None:
    assert evaluate_warmup("period * 4", {"period": 5}) == 20
    assert evaluate_warmup("max(a, b * 2) - 1", {"a": 3, "b": 4}) == 7
    assert evaluate_warmup("period + sqrt(period)", {"period": 16}) == 20
    assert evaluate_warmup("period // 2 + 1", {"period": 21}) == 11
    assert evaluate_warmup("period - 30", {"period": 5}) == 0  # never negative
    assert warmup_names("max(fast, slow) + signal") == {"fast", "slow", "signal"}


@pytest.mark.parametrize(
    "expression",
    ["__import__('os')", "period.real", "[period]", "period if period else 1", "open(1)", "1 +"],
)
def test_warmup_evaluator_rejects_anything_else(expression: str) -> None:
    with pytest.raises(WarmupExpressionError):
        evaluate_warmup(expression, {"period": 3})


def test_warmup_evaluator_needs_numeric_values() -> None:
    with pytest.raises(WarmupExpressionError):
        evaluate_warmup("period * 2", {"period": "14"})
    with pytest.raises(WarmupExpressionError):
        evaluate_warmup("period * 2", {})


# Lookup, search and the database mirror.


def test_lookup_is_case_insensitive_and_unknown_names_fail(catalog: IndicatorCatalog) -> None:
    assert catalog.get(" RSI ").name == "rsi"
    with pytest.raises(UnknownIndicatorError):
        catalog.get("nope")


def test_search_by_category_and_words(catalog: IndicatorCatalog) -> None:
    assert len(catalog.search("trend")) == 20
    names = [s.name for s in catalog.search(None, "bollinger")]
    assert {"bbands", "bbpercent", "bbwidth"} <= set(names)
    assert [s.name for s in catalog.search("momentum", "relative strength")] == ["rsi"]
    assert catalog.search(None, "no such words here") == []


def test_sync_to_db_writes_every_row_and_removes_stale_ones(
    db: Session, catalog: IndicatorCatalog
) -> None:
    db.add(
        Indicator(
            name="gone",
            category="trend",
            display_name="Gone",
            description="x",
            plot="pane",
            inputs_json=[],
            params_json=[],
            outputs_json=[],
            meta_json={},
            sdk_version="0",
        )
    )
    db.commit()
    assert sync_to_db(db, catalog) == len(catalog.specs)
    rows = {row.name: row for row in db.scalars(select(Indicator))}
    assert set(rows) == set(catalog.specs)
    rsi = rows["rsi"]
    assert rsi.category == "momentum" and rsi.plot == "pane" and rsi.available
    assert [p["name"] for p in rsi.params_json] == ["source", "period"]
    assert rsi.outputs_json[0]["name"] == "rsi"
    assert rsi.meta_json["warmup"] == "period * 6" and rsi.warmup_default == 84
    # A second sync updates in place.
    assert sync_to_db(db, catalog) == len(catalog.specs)
    assert len(list(db.scalars(select(Indicator)))) == len(catalog.specs)


def test_metadata_file_has_no_dash_characters() -> None:
    text = indicator_catalog.META_PATH.read_text(encoding="utf-8")
    assert "\u2013" not in text and "\u2014" not in text


def test_get_catalog_is_built_once_per_process() -> None:
    first = indicator_catalog.get_catalog()
    assert indicator_catalog.get_catalog() is first
