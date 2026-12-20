"""The indicator catalogue: every public method of ``openalgo.ta``, described.

Built from two halves, at startup and on demand:

- the live SDK, read with ``inspect.signature``: parameter names, order and
  defaults. A renamed parameter or a changed default is picked up without an
  edit, so the catalogue cannot drift from the SDK on those facts;
- app/data/indicator_meta.json, curated by hand: category, display name,
  description, which data role feeds each series argument, output names,
  overlay or pane, parameter bounds and enums, and warm-up. None of these can
  be read from the SDK (22 methods have no annotations, several return types
  are wrong, and argument names do not identify the OHLCV column).

The two must cover each other exactly. :func:`coverage_problems` lists every
gap (a method the SDK gained or lost, a parameter the metadata does not
classify, a default outside its bounds) and a unit test asserts it is empty.

``available`` is not hard-coded. A self-test runs each indicator on synthetic
bars with its default parameters; one that raises or returns an all-NaN
output is marked unavailable with the reason. (OpenAlgo's registry recorded
vi and ulcerindex as all-NaN on an older build; this is how that is caught
on whatever build is installed.)

Input roles, output names and warm-ups follow OpenAlgo's agent indicator
registry (openalgo/services/agent/indicators/registry.py, AGPL-3.0, the same
licence as this project) and were re-measured against openalgo 2.4.1.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Final

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from app.adapters.openalgo.indicators import library as indicator_library
from app.db.models.indicator import INDICATOR_CATEGORIES, INDICATOR_PLOTS
from app.db.repositories import indicators as indicators_repo
from app.services import indicator_compute
from app.services.indicator_params import (
    IndicatorError,
    UnknownIndicatorError,
    validate_params,
)
from app.services.indicator_spec import (
    EXCHANGE2_PARAM,
    INPUT_ROLES,
    OUTPUT_STYLES,
    OUTPUT_TYPES,
    SOURCE_PARAM,
    SYMBOL2_PARAM,
    ConditionalOutputs,
    IndicatorSpec,
    OutputSpec,
    ParamSpec,
    WarmupExpressionError,
    evaluate_warmup,
    warmup_names,
)

logger = logging.getLogger(__name__)

META_PATH: Final = Path(__file__).resolve().parents[1] / "data" / "indicator_meta.json"
SELF_TEST_BARS: Final = 600  # beta's default period needs 253 bars
SELF_TEST_SEED: Final = 20261220

_ANNOTATION_TYPES: Final[dict[Any, str]] = {
    bool: "bool",
    int: "int",
    float: "float",
    str: "str",
    "bool": "bool",
    "int": "int",
    "float": "float",
    "str": "str",
}


@dataclass(slots=True)
class IndicatorCatalog:
    specs: dict[str, IndicatorSpec]
    categories: tuple[tuple[str, str], ...]
    sdk_version: str
    built_at: datetime
    problems: list[str] = field(default_factory=list)

    def get(self, name: str) -> IndicatorSpec:
        key = (name or "").strip().lower()
        spec = self.specs.get(key)
        if spec is None:
            raise UnknownIndicatorError(f"unknown indicator {name!r}; see list_indicators")
        return spec

    def category_label(self, key: str) -> str:
        return dict(self.categories).get(key, key)

    def search(self, category: str | None = None, search: str | None = None) -> list[IndicatorSpec]:
        """Specs in catalogue order, filtered by category and free text.

        The text matches name, display name, description, category and output
        names, word by word (every word must match somewhere).
        """
        words = [w for w in (search or "").lower().split() if w]
        found: list[IndicatorSpec] = []
        for spec in self.specs.values():
            if category and spec.category != category:
                continue
            haystack = " ".join(
                [spec.name, spec.display_name, spec.description, spec.category]
                + [o.name for o in spec.outputs]
            ).lower()
            if all(word in haystack for word in words):
                found.append(spec)
        return found


# Building.


def load_meta(path: Path = META_PATH) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data: dict[str, Any] = json.load(handle)
    return data


def public_methods(ta_obj: Any) -> list[str]:
    """Public callables of the ``ta`` singleton (128 on openalgo 2.4.1)."""
    return sorted(
        name for name in dir(ta_obj) if not name.startswith("_") and callable(getattr(ta_obj, name))
    )


def sdk_version() -> str:
    try:
        return metadata.version("openalgo")
    except metadata.PackageNotFoundError:
        return "unknown"


def coverage_problems(meta: Mapping[str, Any], ta_obj: Any) -> list[str]:
    """Every way the metadata and the installed SDK disagree. Empty is good."""
    problems: list[str] = []
    entries: Mapping[str, Any] = meta.get("indicators", {})
    live = set(public_methods(ta_obj))
    for name in sorted(live - set(entries)):
        problems.append(f"ta.{name} is not described in indicator_meta.json")
    for name in sorted(set(entries) - live):
        problems.append(f"indicator_meta.json describes {name}, which ta does not have")
    category_keys = [c["key"] for c in meta.get("categories", [])]
    if tuple(category_keys) != INDICATOR_CATEGORIES:
        problems.append(f"categories {category_keys} differ from {list(INDICATOR_CATEGORIES)}")
    for name in sorted(set(entries) & live):
        problems.extend(_entry_problems(name, entries[name], getattr(ta_obj, name), entries))
    return problems


def _entry_problems(
    name: str, entry: Mapping[str, Any], function: Any, entries: Mapping[str, Any]
) -> list[str]:
    out: list[str] = []
    signature = inspect.signature(function)
    sig_params = signature.parameters
    inputs: Mapping[str, str] = entry.get("inputs", {})
    params: Mapping[str, Any] = entry.get("params", {})
    omit = list(entry.get("omit", []))
    if entry.get("category") not in INDICATOR_CATEGORIES:
        out.append(f"{name}: unknown category {entry.get('category')!r}")
    if entry.get("plot") not in INDICATOR_PLOTS:
        out.append(f"{name}: plot must be overlay or pane")
    for key in ("display_name", "description", "warmup"):
        if not isinstance(entry.get(key), str) or not entry.get(key):
            out.append(f"{name}: {key} is missing")
    classified = [*inputs, *params, *omit]
    if len(classified) != len(set(classified)):
        out.append(f"{name}: an argument is listed twice across inputs, params and omit")
    for arg in sig_params:
        if arg not in classified:
            out.append(f"{name}: SDK argument {arg} is not classified in the metadata")
    for arg in classified:
        if arg not in sig_params:
            out.append(f"{name}: metadata names {arg}, which the SDK signature lacks")
    for arg, role in inputs.items():
        if role not in INPUT_ROLES:
            out.append(f"{name}: input {arg} has unknown role {role!r}")
    for pname, pmeta in params.items():
        if pname in sig_params:
            out.extend(_param_problems(name, pname, pmeta, sig_params[pname]))
    for arg in omit:
        if arg in sig_params and sig_params[arg].default is inspect.Parameter.empty:
            out.append(f"{name}: omitted argument {arg} has no SDK default")
    outputs = [_output_name(o) for o in entry.get("outputs", [])]
    if not outputs or len(outputs) != len(set(outputs)):
        out.append(f"{name}: outputs must be a non-empty list of unique names")
    for output in entry.get("outputs", []):
        out.extend(_output_problems(name, output))
    for cond in entry.get("conditional_outputs", []):
        if cond.get("param") not in params:
            out.append(f"{name}: conditional output on unknown parameter {cond.get('param')}")
        for output in cond.get("outputs", []):
            out.extend(_output_problems(name, output))
    try:
        unknown = warmup_names(str(entry.get("warmup", "0"))) - set(params)
        if unknown:
            out.append(f"{name}: warm-up names unknown parameters {sorted(unknown)}")
    except WarmupExpressionError as exc:
        out.append(f"{name}: {exc}")
    suggested_ok = set(params) | {a for a, r in inputs.items() if r == "series"}
    for key in entry.get("suggested", {}):
        if key not in suggested_ok:
            out.append(f"{name}: suggestion for unknown parameter {key}")
    anchor_periods = entry.get("anchor_periods")
    if anchor_periods is not None and (
        not isinstance(anchor_periods, int) or anchor_periods < 1 or "anchor" not in params
    ):
        out.append(f"{name}: anchor_periods needs a positive int and an anchor parameter")
    alias = entry.get("alias_of")
    if alias is not None and alias not in entries:
        out.append(f"{name}: alias_of {alias} is not described")
    return out


def _param_problems(
    name: str, pname: str, pmeta: Mapping[str, Any], sig: inspect.Parameter
) -> list[str]:
    out: list[str] = []
    kind = _param_type(sig, pmeta)
    if kind is None:
        return [f"{name}.{pname}: cannot tell the parameter type"]
    default = None if sig.default is inspect.Parameter.empty else sig.default
    enum = pmeta.get("enum")
    if kind in ("int", "float") and ("min" not in pmeta or "max" not in pmeta):
        out.append(f"{name}.{pname}: numeric parameter without min and max")
    in_bounds = default is None or pmeta.get("min", default) <= default <= pmeta.get("max", default)
    if kind in ("int", "float") and not in_bounds:
        out.append(f"{name}.{pname}: SDK default {default} is outside its bounds")
    if enum is not None:
        if default is None and not pmeta.get("nullable"):
            out.append(f"{name}.{pname}: default None but the enum is not nullable")
        if default is not None and default not in enum:
            out.append(f"{name}.{pname}: SDK default {default!r} is not in its enum")
    if "default" in pmeta:
        out.append(f"{name}.{pname}: defaults come from the SDK; use suggested instead")
    step = pmeta.get("multiple_of")
    if step is not None:
        if kind != "int" or not isinstance(step, int) or step < 2:
            out.append(f"{name}.{pname}: multiple_of must be an int of at least 2")
        elif default is not None and default % step:
            out.append(f"{name}.{pname}: SDK default {default} is not a multiple of {step}")
        elif pmeta.get("min", step) % step:
            out.append(f"{name}.{pname}: min is not a multiple of {step}")
    return out


def _output_name(output: Any) -> str:
    return output if isinstance(output, str) else str(output.get("name", ""))


def _output_problems(name: str, output: Any) -> list[str]:
    if isinstance(output, str):
        return []
    out: list[str] = []
    if output.get("type", "float") not in OUTPUT_TYPES:
        out.append(f"{name}: output {output.get('name')} has unknown type")
    if output.get("style", "line") not in OUTPUT_STYLES:
        out.append(f"{name}: output {output.get('name')} has unknown style")
    return out


def _param_type(sig: inspect.Parameter, pmeta: Mapping[str, Any]) -> str | None:
    """SDK annotation first, then the default's type (22 methods are unannotated)."""
    if pmeta.get("enum") is not None:
        return "str"
    annotation = sig.annotation
    if annotation is not inspect.Parameter.empty and annotation in _ANNOTATION_TYPES:
        return _ANNOTATION_TYPES[annotation]
    default = sig.default
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, str):
        return "str"
    if "min" in pmeta and "max" in pmeta:
        return "int"
    return None


def build_specs(meta: Mapping[str, Any], ta_obj: Any) -> dict[str, IndicatorSpec]:
    """Specs for every method both the SDK and the metadata know, in meta order."""
    entries: Mapping[str, Any] = meta.get("indicators", {})
    live = set(public_methods(ta_obj))
    specs: dict[str, IndicatorSpec] = {}
    for name, entry in entries.items():
        if name not in live:
            continue
        try:
            specs[name] = _build_spec(name, entry, getattr(ta_obj, name))
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("Indicator %s skipped: bad metadata (%s)", name, exc)
    return specs


def _build_spec(name: str, entry: Mapping[str, Any], function: Any) -> IndicatorSpec:
    sig_params = inspect.signature(function).parameters
    inputs: Mapping[str, str] = entry["inputs"]
    suggested: Mapping[str, Any] = entry.get("suggested", {})
    params: list[ParamSpec] = []
    data_inputs: list[tuple[str, str]] = []
    # Parameters in SDK signature order, series arguments of role "series"
    # included: they are caller-chosen, so they are parameters too.
    for arg, sig in sig_params.items():
        if arg in inputs:
            role = inputs[arg]
            if role == "series":
                default = None if sig.default is inspect.Parameter.empty else sig.default
                params.append(
                    ParamSpec(
                        name=arg,
                        type="series",
                        default=default,
                        required=sig.default is inspect.Parameter.empty,
                        nullable=default is None and sig.default is not inspect.Parameter.empty,
                        suggested=suggested.get(arg),
                        description="Price column (close, hl2, ...) or indicator expression",
                    )
                )
            else:
                data_inputs.append((arg, role))
            continue
        pmeta = entry.get("params", {}).get(arg)
        if pmeta is None:
            continue  # omitted: left at the SDK default
        kind = _param_type(sig, pmeta)
        if kind is None:
            raise ValueError(f"cannot tell the type of {arg}")
        required = sig.default is inspect.Parameter.empty
        default = None if required else sig.default
        enum = pmeta.get("enum")
        params.append(
            ParamSpec(
                name=arg,
                type=kind,
                default=default,
                required=required,
                minimum=pmeta.get("min"),
                maximum=pmeta.get("max"),
                enum=tuple(enum) if enum is not None else None,
                nullable=bool(pmeta.get("nullable", False)),
                suggested=suggested.get(arg),
                multiple_of=pmeta.get("multiple_of"),
            )
        )
    roles = [role for _arg, role in data_inputs]
    if roles == ["close"]:
        # Close-only indicators can run on another series (sma of high, rsi
        # of hlc3, highest of an indicator): the service swaps the argument.
        params.insert(
            0,
            ParamSpec(
                name=SOURCE_PARAM,
                type="series",
                default="close",
                sdk_arg=False,
                description="Series to compute on: a price column or an indicator expression",
            ),
        )
    if "close2" in roles:
        params.extend(
            [
                ParamSpec(
                    name=SYMBOL2_PARAM,
                    type="symbol",
                    required=True,
                    sdk_arg=False,
                    description="Second symbol (for example an index)",
                ),
                ParamSpec(
                    name=EXCHANGE2_PARAM,
                    type="exchange",
                    nullable=True,
                    sdk_arg=False,
                    description="Exchange of the second symbol; empty means the same exchange",
                ),
            ]
        )
    value_range = entry.get("range")
    return IndicatorSpec(
        name=name,
        category=entry["category"],
        display_name=entry["display_name"],
        description=entry["description"],
        inputs=tuple(data_inputs),
        params=tuple(params),
        outputs=tuple(_output(o) for o in entry["outputs"]),
        plot=entry["plot"],
        warmup=str(entry["warmup"]),
        conditional_outputs=tuple(
            ConditionalOutputs(
                param=c["param"],
                value=c["value"],
                outputs=tuple(_output(o) for o in c["outputs"]),
            )
            for c in entry.get("conditional_outputs", [])
        ),
        alias_of=entry.get("alias_of"),
        notes=entry.get("notes", ""),
        value_range=(float(value_range[0]), float(value_range[1])) if value_range else None,
        omitted=tuple(entry.get("omit", [])),
        anchor_periods=int(entry.get("anchor_periods", 0)),
    )


def _output(raw: Any) -> OutputSpec:
    if isinstance(raw, str):
        raw = {"name": raw}
    name = str(raw["name"])
    return OutputSpec(
        name=name,
        type=raw.get("type", "float"),
        style=raw.get("style", "markers" if raw.get("type") == "bool" else "line"),
        label=raw.get("label", name.replace("_", " ")),
    )


# Self-test.


def synthetic_frame(bars: int = SELF_TEST_BARS, seed: int = SELF_TEST_SEED) -> pd.DataFrame:
    """Deterministic random-walk daily bars on an IST index (no network)."""
    rng = np.random.default_rng(seed)
    close = 1000.0 + np.cumsum(rng.normal(0.0, 8.0, bars))
    open_ = close + rng.normal(0.0, 4.0, bars)
    high = np.maximum(open_, close) + rng.uniform(0.5, 6.0, bars)
    low = np.minimum(open_, close) - rng.uniform(0.5, 6.0, bars)
    volume = rng.uniform(1e5, 5e5, bars).round()
    index = pd.bdate_range("2023-01-02", periods=bars, tz=indicator_compute.IST_ZONE, name="time")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume, "oi": 0.0},
        index=index,
    )


def self_test(
    specs: Mapping[str, IndicatorSpec], ta_obj: Any, frame: pd.DataFrame | None = None
) -> dict[str, IndicatorSpec]:
    """Run each spec with default parameters; mark the failures unavailable."""
    frame = synthetic_frame() if frame is None else frame
    other = synthetic_frame(len(frame), seed=SELF_TEST_SEED + 1)["close"].to_numpy()
    second = pd.Series(other, index=frame.index)
    staged = dict(specs)

    def lookup(name: str) -> IndicatorSpec:
        spec = staged.get(name)
        if spec is None:
            raise UnknownIndicatorError(f"unknown indicator {name!r}")
        return spec

    tested: dict[str, IndicatorSpec] = {}
    for name, spec in specs.items():
        available, reason, measured, warmup = _test_one(spec, frame, second, lookup, ta_obj)
        tested[name] = spec.with_status(
            available=available, reason=reason, warmup_default=warmup, measured_warmup=measured
        )
        if not available:
            logger.warning("Indicator %s marked unavailable: %s", name, reason)
    return tested


def _test_one(
    spec: IndicatorSpec, frame: pd.DataFrame, second: pd.Series, lookup: Any, ta_obj: Any
) -> tuple[bool, str | None, int | None, int]:
    raw = {p.name: p.suggested for p in spec.params if p.required and p.suggested is not None}
    if spec.needs_second_series:
        raw[SYMBOL2_PARAM] = "SELFTEST"
    try:
        resolved = validate_params(spec, raw, lookup)
    except IndicatorError as exc:
        return False, f"default parameters rejected: {exc}", None, 0
    try:
        with warnings.catch_warnings():
            # vwap warns that a Session anchor on daily bars is degenerate;
            # the self-test only checks that values come back.
            warnings.simplefilter("ignore")
            outputs = indicator_compute.run(resolved, frame, second=second, ta_obj=ta_obj)
    except IndicatorError as exc:
        return False, str(exc), None, resolved.warmup
    except Exception as exc:  # an SDK bug must not stop the catalogue build
        return False, f"{type(exc).__name__}: {exc}", None, resolved.warmup
    firsts: list[int] = []
    for out_name, values in outputs.items():
        first = indicator_compute.first_finite(values)
        if first is None:
            return False, f"output {out_name} is all NaN on synthetic data", None, resolved.warmup
        firsts.append(first)
    return True, None, max(firsts, default=0), resolved.warmup


def build_catalog(
    meta: Mapping[str, Any] | None = None, ta_obj: Any = None, *, run_self_test: bool = True
) -> IndicatorCatalog:
    if ta_obj is None:
        ta_obj = indicator_library()
    meta = load_meta() if meta is None else meta
    problems = coverage_problems(meta, ta_obj)
    for problem in problems:
        logger.error("Indicator catalogue: %s", problem)
    version = sdk_version()
    if meta.get("sdk_version") not in (None, version):
        logger.warning(
            "indicator_meta.json was curated for openalgo %s; installed is %s",
            meta.get("sdk_version"),
            version,
        )
    specs = build_specs(meta, ta_obj)
    if run_self_test:
        specs = self_test(specs, ta_obj)
    else:
        specs = {name: _with_default_warmup(spec) for name, spec in specs.items()}
    categories = tuple((c["key"], c["label"]) for c in meta.get("categories", []))
    return IndicatorCatalog(
        specs=specs,
        categories=categories,
        sdk_version=version,
        built_at=datetime.now(UTC),
        problems=problems,
    )


def _with_default_warmup(spec: IndicatorSpec) -> IndicatorSpec:
    values = {p.name: p.initial for p in spec.params if type(p.initial) in (int, float)}
    try:
        warmup = evaluate_warmup(spec.warmup, values)
    except WarmupExpressionError:
        warmup = 0
    return spec.with_status(
        available=spec.available, reason=None, warmup_default=warmup, measured_warmup=None
    )


# Process-wide catalogue and the database mirror.

_lock = threading.Lock()
_catalog: IndicatorCatalog | None = None


def get_catalog() -> IndicatorCatalog:
    """The catalogue for this process, built on first use."""
    global _catalog
    with _lock:
        if _catalog is None:
            _catalog = build_catalog()
        return _catalog


def rebuild_catalog() -> IndicatorCatalog:
    """Build again (after an SDK upgrade or a metadata edit) and swap it in."""
    global _catalog
    fresh = build_catalog()
    with _lock:
        _catalog = fresh
    return fresh


def catalog_rows(catalog: IndicatorCatalog) -> Iterable[dict[str, Any]]:
    for spec in catalog.specs.values():
        full = spec.to_dict()
        yield {
            "name": spec.name,
            "category": spec.category,
            "display_name": spec.display_name,
            "description": spec.description,
            "plot": spec.plot,
            "inputs_json": full["inputs"],
            "params_json": full["params"],
            "outputs_json": full["outputs"],
            "meta_json": {
                "warmup": spec.warmup,
                "conditional_outputs": full["conditional_outputs"],
                "range": full["range"],
                "alias_of": spec.alias_of,
                "notes": spec.notes,
                "second_series": spec.needs_second_series,
                "measured_warmup": spec.measured_warmup,
                "anchor_periods": spec.anchor_periods,
            },
            "warmup_default": spec.warmup_default,
            "available": spec.available,
            "unavailable_reason": spec.unavailable_reason,
            "sdk_version": catalog.sdk_version,
        }


def sync_to_db(db: Session, catalog: IndicatorCatalog) -> int:
    """Mirror the catalogue into the indicators table (commits)."""
    count = indicators_repo.replace_all(db, catalog_rows(catalog))
    db.commit()
    return count
