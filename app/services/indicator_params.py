"""Validate indicator parameters against the catalogue.

Callers (the agent, saved preferences, the HTML form, JSON clients) send
parameters in loose shapes: JSON numbers arrive as float, form fields as
strings. Everything is coerced to the exact Python type the SDK expects here,
because the SDK is strict in surprising ways (``validate_period`` rejects
``14.0`` and ``numpy.int64(14)`` with a TypeError). Unknown parameters are
rejected rather than ignored, so a typo never silently falls back to a
default.

Series parameters (the helpers' series1/series2, ``source``) accept a
reference: a price column ("close", "hl2"), an indicator expression such as
``sma(period=20)`` or ``macd(fast_period=8).signal_line``, or the equivalent
dict ``{"indicator": "sma", "params": {"period": 20}, "output": "sma"}``.
References nest up to :data:`MAX_REF_DEPTH` levels.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from app.adapters.openalgo import exchanges
from app.services.indicator_spec import (
    IndicatorSpec,
    OutputSpec,
    ParamSpec,
    evaluate_warmup,
)

# Columns a series reference may name. hl2, hlc3 and ohlc4 are derived from
# the bars on the fly.
PRICE_COLUMNS: Final[tuple[str, ...]] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
    "hl2",
    "hlc3",
    "ohlc4",
)
MAX_REF_DEPTH: Final = 3
MAX_EXPRESSION_LENGTH: Final = 400

_TRUE: Final = frozenset({"true", "1", "yes", "on"})
_FALSE: Final = frozenset({"false", "0", "no", "off"})
_NULL: Final = frozenset({"", "none", "null"})
_INT_TEXT: Final = re.compile(r"^[+-]?\d+$")
# Longest integer text accepted. Every bound in the catalogue is far below
# 10**18; a longer digit string is a mistake, and past about 4300 digits
# Python's int() raises its own ValueError (and float() overflows to inf).
MAX_INT_DIGITS: Final = 18
# A number followed by m or M: in this project's timeframe codes (and in the
# vwap and pivot_points anchors) lower-case m is minutes and upper-case M is
# months, so such a token is never matched case-insensitively.
_MINUTE_MONTH_TOKEN: Final = re.compile(r"^\d+[mM]$")


class IndicatorError(ValueError):
    """Base for catalogue and parameter errors. ``error_type`` is API-facing."""

    error_type = "indicator_error"


class UnknownIndicatorError(IndicatorError):
    error_type = "unknown_indicator"


class IndicatorUnavailableError(IndicatorError):
    error_type = "indicator_unavailable"


class IndicatorParamError(IndicatorError):
    error_type = "invalid_params"


SpecLookup = Callable[[str], IndicatorSpec]


@dataclass(frozen=True, slots=True)
class SeriesInput:
    """A resolved series parameter: a price column or a nested indicator output."""

    column: str | None = None
    spec: ResolvedSpec | None = None
    output: str | None = None

    @property
    def warmup(self) -> int:
        return self.spec.warmup if self.spec is not None else 0

    def label(self) -> str:
        if self.column is not None:
            return self.column
        if self.spec is None:
            return ""
        return f"{self.spec.label()}.{self.output}"


@dataclass(frozen=True, slots=True)
class ResolvedSpec:
    """An indicator with every parameter validated and defaults filled in.

    ``values`` holds plain Python values for scalar parameters and
    :class:`SeriesInput` objects for series parameters.
    """

    spec: IndicatorSpec
    values: dict[str, Any]
    outputs: tuple[OutputSpec, ...]
    own_warmup: int
    series: dict[str, SeriesInput] = field(default_factory=dict)

    @property
    def warmup(self) -> int:
        nested = max((s.warmup for s in self.series.values()), default=0)
        return self.own_warmup + nested

    def public_params(self) -> dict[str, Any]:
        """Parameter values as JSON-safe data (series shown as their label)."""
        return {
            name: (value.label() if isinstance(value, SeriesInput) else value)
            for name, value in self.values.items()
        }

    def label(self) -> str:
        args = ", ".join(f"{k}={v}" for k, v in self.public_params().items() if v is not None)
        return f"{self.spec.name}({args})"


def validate_params(
    spec: IndicatorSpec,
    raw: Mapping[str, Any] | None,
    lookup: SpecLookup,
    *,
    depth: int = 0,
) -> ResolvedSpec:
    """Check ``raw`` against ``spec`` and return the resolved parameters.

    Raises IndicatorParamError naming the indicator and parameter, or
    IndicatorUnavailableError when the self-test marked the indicator broken.
    """
    if not spec.available:
        raise IndicatorUnavailableError(
            f"{spec.name} is not available on this SDK build: {spec.unavailable_reason}"
        )
    given = dict(raw or {})
    if not all(isinstance(key, str) for key in given):
        raise IndicatorParamError(f"{spec.name}: parameter names must be strings")
    unknown = sorted(set(given) - {p.name for p in spec.params})
    if unknown:
        allowed = ", ".join(p.name for p in spec.params) or "none"
        raise IndicatorParamError(
            f"{spec.name}: unknown parameter {', '.join(unknown)} (allowed: {allowed})"
        )

    values: dict[str, Any] = {}
    series: dict[str, SeriesInput] = {}
    for param in spec.params:
        if param.name in given:
            value = coerce_value(spec, param, given[param.name], lookup, depth)
        elif param.required:
            hint = f"; for example {param.suggested!r}" if param.suggested is not None else ""
            raise IndicatorParamError(f"{spec.name}: {param.name} is required{hint}")
        elif param.type == "series" and isinstance(param.default, str):
            value = coerce_value(spec, param, param.default, lookup, depth)
        else:
            value = param.default
        values[param.name] = value
        if isinstance(value, SeriesInput):
            series[param.name] = value

    numeric = {k: v for k, v in values.items() if type(v) in (int, float)}
    try:
        own = evaluate_warmup(spec.warmup, numeric)
    except ValueError as exc:
        raise IndicatorParamError(f"{spec.name}: cannot size the warm-up: {exc}") from exc
    return ResolvedSpec(
        spec=spec,
        values=values,
        outputs=spec.outputs_for(values),
        own_warmup=own,
        series=series,
    )


def coerce_value(
    spec: IndicatorSpec, param: ParamSpec, value: Any, lookup: SpecLookup, depth: int
) -> Any:
    where = f"{spec.name}.{param.name}"
    if param.type == "str" and param.enum is not None and isinstance(value, str):
        # An enum option wins over the empty-value words: obv_smoothed's
        # ma_type has the SDK default and option "None", a string.
        option = _match_enum(where, param, value.strip())
        if option is not None:
            return option
    if value is None or (isinstance(value, str) and value.strip().lower() in _NULL):
        if param.nullable:
            return None
        raise IndicatorParamError(f"{where} must not be empty")
    kind = param.type
    if kind == "int":
        return _bounded(where, param, _to_int(where, value))
    if kind == "float":
        return _bounded(where, param, _to_float(where, value))
    if kind == "bool":
        return _to_bool(where, value)
    if kind == "str":
        return _to_enum(where, param, value)
    if kind == "series":
        return resolve_series(where, value, lookup, depth)
    if kind == "symbol":
        try:
            return exchanges.normalise_symbol(_text(where, value))
        except ValueError as exc:
            raise IndicatorParamError(f"{where}: {exc}") from exc
    if kind == "exchange":
        try:
            return exchanges.normalise_exchange(_text(where, value))
        except ValueError as exc:
            raise IndicatorParamError(f"{where}: {exc}") from exc
    raise IndicatorParamError(f"{where}: unsupported parameter type {kind}")


def _text(where: str, value: Any) -> str:
    if not isinstance(value, str):
        raise IndicatorParamError(f"{where} must be a string")
    return value


def _to_int(where: str, value: Any) -> int:
    # bool is an int subclass; True as a period is always a caller bug.
    if isinstance(value, bool):
        raise IndicatorParamError(f"{where} must be an integer, got a boolean")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        raise IndicatorParamError(f"{where} must be a whole number, got {value!r}")
    if isinstance(value, str) and _INT_TEXT.match(value.strip()):
        return _int_text(where, value.strip())
    if isinstance(value, str):
        try:
            number = float(value)
        except (ValueError, OverflowError):
            number = math.nan
        if math.isfinite(number) and number.is_integer():
            return int(number)
    raise IndicatorParamError(f"{where} must be an integer, got {value!r}")


def _int_text(where: str, text: str) -> int:
    if len(text.lstrip("+-")) > MAX_INT_DIGITS:
        raise IndicatorParamError(f"{where}: {text[:24]}... has too many digits")
    return int(text)


def _to_float(where: str, value: Any) -> float:
    if isinstance(value, bool):
        raise IndicatorParamError(f"{where} must be a number, got a boolean")
    if isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError as exc:
            raise IndicatorParamError(f"{where} must be a finite number") from exc
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError as exc:
            raise IndicatorParamError(f"{where} must be a number, got {value!r}") from exc
    else:
        raise IndicatorParamError(f"{where} must be a number, got {type(value).__name__}")
    if not math.isfinite(number):
        raise IndicatorParamError(f"{where} must be a finite number")
    return number


def _to_bool(where: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    raise IndicatorParamError(f"{where} must be true or false, got {value!r}")


def _to_enum(where: str, param: ParamSpec, value: Any) -> str:
    text = _text(where, value).strip()
    if param.enum is None:
        if len(text) > 64:
            raise IndicatorParamError(f"{where} is too long")
        return text
    option = _match_enum(where, param, text)
    if option is not None:
        return option
    raise IndicatorParamError(f"{where} must be one of {', '.join(param.enum)}; got {text!r}")


def _match_enum(where: str, param: ParamSpec, text: str) -> str | None:
    """The enum option ``text`` names, None when it names none.

    An exact match first. Otherwise case is ignored so "week" and "sma" work
    (the SDK always gets its own spelling: several of its checks are exact
    string compares), but only when exactly one option matches and the text
    is not a number plus m or M, where case is the meaning: "1M" must not
    silently become the 1-minute anchor "1m".
    """
    options = param.enum or ()
    if text in options:
        return text
    folded = [option for option in options if option.lower() == text.lower()]
    if not folded:
        return None
    if len(folded) == 1 and not _MINUTE_MONTH_TOKEN.match(text):
        return folded[0]
    hints = list(folded)
    if text.endswith("M") and text[:-1] == "1" and "Month" in options:
        hints.insert(0, "Month")
    raise IndicatorParamError(
        f"{where}: {text!r} matches no option exactly (m is minutes, M is months); "
        f"did you mean {' or '.join(hints)}?"
    )


def _bounded[N: (int, float)](where: str, param: ParamSpec, number: N) -> N:
    if param.minimum is not None and number < param.minimum:
        raise IndicatorParamError(f"{where} must be at least {param.minimum}; got {number}")
    if param.maximum is not None and number > param.maximum:
        raise IndicatorParamError(f"{where} must be at most {param.maximum}; got {number}")
    if param.multiple_of is not None and number % param.multiple_of:
        step = param.multiple_of
        raise IndicatorParamError(f"{where} must be a multiple of {step}; got {number}")
    return number


# Series references.


def resolve_series(where: str, value: Any, lookup: SpecLookup, depth: int) -> SeriesInput:
    ref = parse_series_ref(where, value)
    if "column" in ref:
        return SeriesInput(column=ref["column"])
    if depth + 1 > MAX_REF_DEPTH:
        raise IndicatorParamError(f"{where}: references nest at most {MAX_REF_DEPTH} levels")
    nested_spec = lookup(ref["indicator"])
    if nested_spec.needs_second_series:
        raise IndicatorParamError(
            f"{where}: {nested_spec.name} needs a second symbol and cannot be nested"
        )
    params = ref.get("params") or {}
    if not isinstance(params, Mapping):
        raise IndicatorParamError(f"{where}: params of a reference must be an object")
    resolved = validate_params(nested_spec, params, lookup, depth=depth + 1)
    names = [o.name for o in resolved.outputs]
    output = ref.get("output") or names[0]
    if output not in names:
        raise IndicatorParamError(
            f"{where}: {nested_spec.name} has no output {output!r} (outputs: {', '.join(names)})"
        )
    if len(names) > 1 and not ref.get("output"):
        # Picking the first of several outputs silently would hide a mistake
        # such as macd() meaning the histogram.
        raise IndicatorParamError(
            f"{where}: {nested_spec.name} has several outputs; choose one with "
            f".output ({', '.join(names)})"
        )
    return SeriesInput(spec=resolved, output=output)


def parse_series_ref(where: str, value: Any) -> dict[str, Any]:
    """Normalise a reference to {"column": c} or {"indicator", "params", "output"}."""
    if isinstance(value, Mapping):
        if "column" in value:
            column = str(value["column"]).strip().lower()
            if column not in PRICE_COLUMNS:
                raise IndicatorParamError(f"{where}: unknown column {column!r}")
            return {"column": column}
        name = value.get("indicator", value.get("name"))
        if not isinstance(name, str) or not name:
            raise IndicatorParamError(f"{where}: a reference needs a column or an indicator name")
        extra = set(value) - {"indicator", "name", "params", "output"}
        if extra:
            raise IndicatorParamError(f"{where}: unknown reference keys {', '.join(sorted(extra))}")
        return {
            "indicator": name.strip().lower(),
            "params": value.get("params") or {},
            "output": value.get("output"),
        }
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in PRICE_COLUMNS:
            return {"column": text.lower()}
        if len(text) > MAX_EXPRESSION_LENGTH:
            raise IndicatorParamError(f"{where}: expression is too long")
        return _ExpressionParser(where, text).parse()
    raise IndicatorParamError(f"{where}: expected a column name or an indicator reference")


_TOKEN = re.compile(
    r"""\s*(?:
        (?P<number>[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
      | (?P<string>"[^"]*"|'[^']*')
      | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<punct>[(),=.])
    )""",
    re.VERBOSE,
)


class _ExpressionParser:
    """Recursive descent parser for ``name(arg=value, ...)[.output]``.

    Values are numbers, quoted strings, true/false/null, bare words (column
    names or enum values such as Week) or nested expressions. Only keyword
    arguments are accepted: positional SDK arguments have traps (median_bands
    binds an int to its ``source`` series).
    """

    def __init__(self, where: str, text: str) -> None:
        self.where = where
        self.tokens = self._tokenise(text)
        self.pos = 0

    def _tokenise(self, text: str) -> list[tuple[str, str]]:
        tokens: list[tuple[str, str]] = []
        pos = 0
        while pos < len(text):
            if text[pos:].strip() == "":
                break
            match = _TOKEN.match(text, pos)
            if match is None or match.end() == pos:
                raise IndicatorParamError(f"{self.where}: cannot parse {text!r} near {pos}")
            kind = match.lastgroup or ""
            tokens.append((kind, match.group(kind)))
            pos = match.end()
        return tokens

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _take(self, kind: str, text: str | None = None) -> str:
        token = self._peek()
        if token is None or token[0] != kind or (text is not None and token[1] != text):
            expected = text or kind
            raise IndicatorParamError(f"{self.where}: expected {expected} in expression")
        self.pos += 1
        return token[1]

    def parse(self) -> dict[str, Any]:
        ref = self._reference(self._take("ident"))
        if self._peek() is not None:
            raise IndicatorParamError(f"{self.where}: unexpected text after the expression")
        return ref

    def _reference(self, name: str) -> dict[str, Any]:
        lowered = name.lower()
        params: dict[str, Any] = {}
        if self._peek() == ("punct", "("):
            self.pos += 1
            while self._peek() != ("punct", ")"):
                key = self._take("ident")
                self._take("punct", "=")
                if key in params:
                    raise IndicatorParamError(f"{self.where}: {key} given twice")
                params[key] = self._value()
                if self._peek() == ("punct", ","):
                    self.pos += 1
                elif self._peek() != ("punct", ")"):
                    raise IndicatorParamError(f"{self.where}: expected , or ) in expression")
            self.pos += 1
        elif lowered in PRICE_COLUMNS:
            return {"column": lowered}
        output = None
        if self._peek() == ("punct", "."):
            self.pos += 1
            output = self._take("ident")
        return {"indicator": lowered, "params": params, "output": output}

    def _value(self) -> Any:
        token = self._peek()
        if token is None:
            raise IndicatorParamError(f"{self.where}: missing value in expression")
        kind, text = token
        self.pos += 1
        if kind == "number":
            if _INT_TEXT.match(text):
                return _int_text(self.where, text)
            try:
                number = float(text)
            except OverflowError:
                number = math.inf
            if not math.isfinite(number):
                raise IndicatorParamError(f"{self.where}: {text[:24]} is not a finite number")
            return number
        if kind == "string":
            return text[1:-1]
        if kind == "ident":
            lowered = text.lower()
            if lowered in ("true", "false"):
                return lowered == "true"
            if lowered in ("null", "none"):
                return None
            nxt = self._peek()
            if nxt in (("punct", "("), ("punct", ".")):
                return self._reference(text)
            # A bare word: a column for series parameters, an enum value or
            # string otherwise. Coercion decides by the parameter's type.
            return text
        raise IndicatorParamError(f"{self.where}: unexpected {text!r} in expression")
