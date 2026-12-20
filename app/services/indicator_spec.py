"""Catalogue entry types and the warm-up expression evaluator.

An :class:`IndicatorSpec` describes one public method of ``openalgo.ta``: which
OHLCV columns feed which SDK argument, which parameters a caller may set (with
type, SDK default, bounds and enum), what the returned series are called and
how many bars of warm-up the result needs. Specs are built by
app/services/indicator_catalog.py; this module has no SDK dependency so the
validation and compute modules can share it without import cycles.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

# Data roles an SDK series argument can be fed from.
# - open..volume, oi: a column of the requested bars;
# - time: the bar times (IST DatetimeIndex) for anchored indicators;
# - close2: the close of a second symbol (correlation, beta);
# - series: a caller-chosen series, exposed as a parameter of type "series".
PRICE_ROLES: Final[tuple[str, ...]] = ("open", "high", "low", "close", "volume", "oi")
INPUT_ROLES: Final[tuple[str, ...]] = (*PRICE_ROLES, "time", "close2", "series")

PARAM_TYPES: Final[tuple[str, ...]] = (
    "int",
    "float",
    "bool",
    "str",
    "series",
    "symbol",
    "exchange",
)
OUTPUT_TYPES: Final[tuple[str, ...]] = ("float", "bool")
OUTPUT_STYLES: Final[tuple[str, ...]] = ("line", "histogram", "markers", "dots", "state")

# Parameters added by the service rather than taken from the SDK signature.
SOURCE_PARAM: Final = "source"
SYMBOL2_PARAM: Final = "symbol2"
EXCHANGE2_PARAM: Final = "exchange2"


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """One parameter a caller may set.

    ``default`` is the SDK's own default (None when the SDK declares none, in
    which case ``required`` is True and ``suggested`` is what the UI pre-fills).
    ``sdk_arg`` is False for parameters the service adds (``source``,
    ``symbol2``, ``exchange2``); those are never passed to the SDK by name.
    """

    name: str
    type: str
    default: Any = None
    required: bool = False
    minimum: float | None = None
    maximum: float | None = None
    enum: tuple[str, ...] | None = None
    nullable: bool = False
    suggested: Any = None
    sdk_arg: bool = True
    description: str = ""
    # The SDK only accepts multiples of this (frama needs an even period).
    multiple_of: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "default": self.default,
            "required": self.required,
        }
        if self.minimum is not None:
            data["min"] = self.minimum
        if self.maximum is not None:
            data["max"] = self.maximum
        if self.multiple_of is not None:
            data["multiple_of"] = self.multiple_of
        if self.enum is not None:
            data["enum"] = list(self.enum)
        if self.nullable:
            data["nullable"] = True
        if self.suggested is not None:
            data["suggested"] = self.suggested
        if not self.sdk_arg:
            data["service_param"] = True
        if self.description:
            data["description"] = self.description
        return data

    @property
    def initial(self) -> Any:
        """Value a form starts with: the SDK default, else the suggestion."""
        return self.default if self.default is not None else self.suggested


@dataclass(frozen=True, slots=True)
class OutputSpec:
    name: str
    type: str = "float"
    style: str = "line"
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label or self.name,
            "type": self.type,
            "style": self.style,
        }


@dataclass(frozen=True, slots=True)
class ConditionalOutputs:
    """Outputs returned instead of the defaults when ``param`` equals ``value``.

    Three SDK methods change their return arity with an argument
    (obv_smoothed, variance, ulcerindex, and psar with return_trend).
    """

    param: str
    value: Any
    outputs: tuple[OutputSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "param": self.param,
            "value": self.value,
            "outputs": [o.to_dict() for o in self.outputs],
        }


@dataclass(frozen=True, slots=True)
class IndicatorSpec:
    name: str
    category: str
    display_name: str
    description: str
    # (sdk argument, role) for every series argument that is not a parameter.
    inputs: tuple[tuple[str, str], ...]
    params: tuple[ParamSpec, ...]
    outputs: tuple[OutputSpec, ...]
    plot: str
    warmup: str
    conditional_outputs: tuple[ConditionalOutputs, ...] = ()
    alias_of: str | None = None
    notes: str = ""
    value_range: tuple[float, float] | None = None
    omitted: tuple[str, ...] = ()
    available: bool = True
    unavailable_reason: str | None = None
    warmup_default: int = 0
    measured_warmup: int | None = None
    # Anchored indicators (vwap, pivot_points): whole anchor periods a value
    # needs before it is right. The warm-up then depends on the timeframe and
    # the anchor, which a warm-up expression over parameters cannot say;
    # app/services/indicator_anchor.py sizes and trims it.
    anchor_periods: int = 0
    _by_name: Mapping[str, ParamSpec] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_by_name", {p.name: p for p in self.params})

    def param(self, name: str) -> ParamSpec | None:
        return self._by_name.get(name)

    @property
    def needs_second_series(self) -> bool:
        return any(role == "close2" for _arg, role in self.inputs)

    @property
    def source_arg(self) -> str | None:
        """SDK argument the ``source`` parameter replaces, when it exists."""
        source = self.param(SOURCE_PARAM)
        if source is None or source.sdk_arg:
            return None
        for arg, role in self.inputs:
            if role == "close":
                return arg
        return None

    def outputs_for(self, values: Mapping[str, Any]) -> tuple[OutputSpec, ...]:
        """Output names for the given parameter values (conditional arity)."""
        for cond in self.conditional_outputs:
            if values.get(cond.param) == cond.value:
                return cond.outputs
        return self.outputs

    def with_status(
        self,
        *,
        available: bool,
        reason: str | None,
        warmup_default: int,
        measured_warmup: int | None,
    ) -> IndicatorSpec:
        return IndicatorSpec(
            name=self.name,
            category=self.category,
            display_name=self.display_name,
            description=self.description,
            inputs=self.inputs,
            params=self.params,
            outputs=self.outputs,
            plot=self.plot,
            warmup=self.warmup,
            conditional_outputs=self.conditional_outputs,
            alias_of=self.alias_of,
            notes=self.notes,
            value_range=self.value_range,
            omitted=self.omitted,
            available=available,
            unavailable_reason=reason,
            warmup_default=warmup_default,
            measured_warmup=measured_warmup,
            anchor_periods=self.anchor_periods,
        )

    def summary(self) -> dict[str, Any]:
        """Short form for list_indicators: enough to choose, not to call."""
        return {
            "name": self.name,
            "display_name": self.display_name,
            "category": self.category,
            "description": self.description,
            "plot": self.plot,
            "outputs": [o.name for o in self.outputs],
            "params": [p.name for p in self.params],
            "second_series": self.needs_second_series,
            "available": self.available,
            "alias_of": self.alias_of,
        }

    def to_dict(self) -> dict[str, Any]:
        """Full description, as returned by describe_indicator."""
        return {
            "name": self.name,
            "display_name": self.display_name,
            "category": self.category,
            "description": self.description,
            "plot": self.plot,
            "inputs": [{"arg": arg, "role": role} for arg, role in self.inputs],
            "params": [p.to_dict() for p in self.params],
            "outputs": [o.to_dict() for o in self.outputs],
            "conditional_outputs": [c.to_dict() for c in self.conditional_outputs],
            "warmup": {
                "expression": self.warmup,
                "default_bars": self.warmup_default,
                "anchor_periods": self.anchor_periods,
            },
            "range": list(self.value_range) if self.value_range else None,
            "second_series": self.needs_second_series,
            "alias_of": self.alias_of,
            "notes": self.notes,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
        }


# Warm-up expressions.
#
# The curated metadata states warm-up as a small arithmetic expression over the
# indicator's own parameters ("period * 4", "slow_period + signal_period"), so
# the padding follows the parameters a caller actually chose. They are parsed
# with ast and evaluated by a whitelist walker; nothing is ever passed to eval.

_FUNCTIONS: Final[dict[str, Any]] = {"max": max, "min": min, "sqrt": math.sqrt}
_BINOPS: Final[dict[type[ast.operator], Any]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
}
MAX_WARMUP_BARS: Final = 50_000


class WarmupExpressionError(ValueError):
    """The warm-up expression is malformed or names an unknown parameter."""


def warmup_names(expression: str) -> set[str]:
    """Parameter names an expression refers to (function names excluded)."""
    tree = _parse(expression)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in _FUNCTIONS:
            names.add(node.id)
    return names


def evaluate_warmup(expression: str, values: Mapping[str, Any]) -> int:
    """Bars of warm-up for ``expression`` with the given parameter values."""
    result = _eval(_parse(expression).body, values)
    if not math.isfinite(result):
        raise WarmupExpressionError(f"warm-up {expression!r} is not finite")
    return int(min(MAX_WARMUP_BARS, max(0, math.ceil(result))))


def _parse(expression: str) -> ast.Expression:
    try:
        return ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise WarmupExpressionError(f"bad warm-up expression {expression!r}") from exc


def _eval(node: ast.AST, values: Mapping[str, Any]) -> float:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return float(node.value)
    if isinstance(node, ast.Name):
        value = values.get(node.id)
        if type(value) not in (int, float):
            raise WarmupExpressionError(f"warm-up needs a numeric value for {node.id!r}")
        return float(value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        return float(_BINOPS[type(node.op)](_eval(node.left, values), _eval(node.right, values)))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval(node.operand, values)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCTIONS
        and node.args
        and not node.keywords
    ):
        args = [_eval(arg, values) for arg in node.args]
        return float(_FUNCTIONS[node.func.id](*args))
    raise WarmupExpressionError(f"unsupported element in warm-up expression: {ast.dump(node)}")
