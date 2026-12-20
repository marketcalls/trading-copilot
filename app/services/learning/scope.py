"""Scope of a proposal, best practice or memory: where a piece of knowledge applies.

A scope is four lists: ``symbols``, ``exchanges``, ``timeframes`` and
``task_tags``. An empty list matches anything, so a scope with every list
empty is global. Matching is deterministic and explainable (no embeddings):
a non-empty list must intersect the turn's values, and each matching list
adds to a specificity score that retrieval uses to rank items.

The normaliser accepts the singular spellings too (``symbol``, ``exchange``,
``timeframe``, ``tags``) and ``global: true``, because a scope arrives from
a model's tool call or a form, and either may use them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

from app.adapters.openalgo.exchanges import normalise_exchange, normalise_symbol
from app.core.markets import normalise_tf_code
from app.services.timeframe_rules import parse_timeframe

SCOPE_KEYS: Final[tuple[str, ...]] = ("symbols", "exchanges", "timeframes", "task_tags")
_SINGULAR: Final[dict[str, str]] = {
    "symbol": "symbols",
    "exchange": "exchanges",
    "timeframe": "timeframes",
    "task_tag": "task_tags",
    "tags": "task_tags",
}
MAX_SCOPE_VALUES: Final = 12
_TAG: Final = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")

# Specificity weights: a symbol-specific rule outranks a timeframe-specific
# one, which outranks a tag match; a global item scores zero.
WEIGHTS: Final[dict[str, int]] = {"symbols": 8, "timeframes": 4, "task_tags": 2, "exchanges": 1}


class ScopeError(ValueError):
    """A scope value that cannot be used (unknown exchange, bad timeframe...)."""


def empty_scope() -> dict[str, list[str]]:
    return {key: [] for key in SCOPE_KEYS}


def _values(raw: Any) -> list[Any]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str | int | float):
        return [raw]
    if isinstance(raw, Iterable) and not isinstance(raw, Mapping):
        return [v for v in raw if v is not None and v != ""]
    raise ScopeError("scope values must be a string or a list of strings")


def _timeframe(value: Any) -> str:
    code = normalise_tf_code(str(value))
    try:
        return parse_timeframe(code).code
    except ValueError as exc:
        raise ScopeError(f"unknown timeframe in scope: {code!r}") from exc


def _tag(value: Any) -> str:
    tag = str(value).strip().lower().replace(" ", "_")
    if not _TAG.match(tag):
        raise ScopeError(f"task tag {value!r} must be a short word such as balance or trend")
    return tag


def _one(key: str, value: Any) -> str:
    try:
        if key == "symbols":
            return normalise_symbol(str(value))
        if key == "exchanges":
            return normalise_exchange(str(value))
    except ValueError as exc:
        raise ScopeError(str(exc)) from exc
    if key == "timeframes":
        return _timeframe(value)
    return _tag(value)


def normalise_scope(raw: Any) -> dict[str, list[str]]:
    """The canonical scope dict (sorted, deduplicated lists). Raises ScopeError."""
    if raw is None:
        return empty_scope()
    if not isinstance(raw, Mapping):
        raise ScopeError("scope must be an object")
    merged: dict[str, list[Any]] = {key: [] for key in SCOPE_KEYS}
    for name, value in raw.items():
        key = _SINGULAR.get(str(name), str(name))
        if key == "global":
            continue
        if key not in merged:
            raise ScopeError(f"unknown scope field: {name}")
        merged[key].extend(_values(value))
    if raw.get("global") is True and any(merged.values()):
        raise ScopeError("a global scope cannot also name symbols, timeframes or tags")
    out: dict[str, list[str]] = {}
    for key in SCOPE_KEYS:
        cleaned = sorted({_one(key, v) for v in merged[key]})
        if len(cleaned) > MAX_SCOPE_VALUES:
            raise ScopeError(f"at most {MAX_SCOPE_VALUES} {key} in a scope")
        out[key] = cleaned
    return out


def stored_scope(raw: Any) -> dict[str, list[str]]:
    """A scope read back from a row; never raises (a bad row reads as global)."""
    try:
        return normalise_scope(raw)
    except ScopeError:
        return empty_scope()


def is_global(scope: Mapping[str, Any]) -> bool:
    return not any(scope.get(key) for key in SCOPE_KEYS)


def describe(scope: Mapping[str, Any]) -> str:
    """A short human label: "RELIANCE, W, tags: balance" or "global"."""
    parts: list[str] = []
    for key in ("symbols", "exchanges", "timeframes"):
        parts.extend(scope.get(key) or [])
    tags = scope.get("task_tags") or []
    if tags:
        parts.append("tags: " + ", ".join(tags))
    return ", ".join(parts) if parts else "global"


def match_score(
    scope: Mapping[str, Any],
    *,
    symbol: str | None,
    exchange: str | None,
    timeframes: Iterable[str],
    task_tags: Iterable[str],
    tags_filter: bool,
) -> int | None:
    """The specificity score of ``scope`` for a turn, or None when it does not apply.

    ``tags_filter`` False means the turn is a general analysis, so an item
    with task tags still applies (it just earns no tag points).
    """
    wanted: dict[str, set[str]] = {
        "symbols": {symbol.upper()} if symbol else set(),
        "exchanges": {exchange.upper()} if exchange else set(),
        "timeframes": set(timeframes),
        "task_tags": set(task_tags),
    }
    score = 0
    for key in SCOPE_KEYS:
        values = set(scope.get(key) or [])
        if not values:
            continue
        overlap = values & wanted[key]
        if overlap:
            score += WEIGHTS[key] * (len(overlap) if key == "task_tags" else 1)
        elif key == "task_tags" and not tags_filter:
            continue
        else:
            return None
    return score
