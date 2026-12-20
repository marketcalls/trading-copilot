"""Scope of a proposal, best practice or memory: where a piece of knowledge applies.

A scope is four lists: ``symbols``, ``exchanges``, ``timeframes`` and
``task_tags``. An empty list matches anything, so a scope with every list
empty is global. Matching is deterministic and explainable (no embeddings):
a non-empty list must intersect the turn's values, and each matching list
adds to a specificity score that retrieval uses to rank items.

The normaliser accepts the singular spellings too (``symbol``, ``exchange``,
``timeframe``, ``tags``) and ``global: true``, because a scope arrives from
a model's tool call or a form, and either may use them.

Task tags come from one closed vocabulary, :data:`TASK_TAGS`, the same one
retrieval infers from a chat message (retrieval.TASK_KEYWORDS). A tag the
retrieval side can never produce would make an approved item silently
never apply, so common spellings are mapped (``balance`` and ``range`` to
``balance_zone``, ``swings`` and ``pivots`` to ``swing`` ...) and anything
else is refused with the allowed list, so the model or the user can fix it.
Rows saved before the vocabulary existed are read leniently: synonyms are
mapped and unknown tags kept (never widened to global).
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

# The one task tag vocabulary (retrieval.TASK_KEYWORDS has exactly these keys).
TASK_TAGS: Final[tuple[str, ...]] = (
    "balance_zone",
    "indicator",
    "support_resistance",
    "swing",
    "topdown",
    "trend",
    "zone",
)
# Spellings a model or a person is likely to use for a canonical tag.
TAG_SYNONYMS: Final[dict[str, str]] = {
    "balance": "balance_zone",
    "balance_zones": "balance_zone",
    "balance-zone": "balance_zone",
    "range": "balance_zone",
    "ranges": "balance_zone",
    "consolidation": "balance_zone",
    "box": "balance_zone",
    "base": "balance_zone",
    "sideways": "balance_zone",
    "swings": "swing",
    "pivot": "swing",
    "pivots": "swing",
    "swing_points": "swing",
    "trends": "trend",
    "trendline": "trend",
    "trendlines": "trend",
    "trend_line": "trend",
    "trend_lines": "trend",
    "support": "support_resistance",
    "resistance": "support_resistance",
    "levels": "support_resistance",
    "level": "support_resistance",
    "sr": "support_resistance",
    "s_r": "support_resistance",
    "supply": "support_resistance",
    "demand": "support_resistance",
    "supply_demand": "support_resistance",
    "indicators": "indicator",
    "ema": "indicator",
    "sma": "indicator",
    "rsi": "indicator",
    "macd": "indicator",
    "top_down": "topdown",
    "top-down": "topdown",
    "multi_timeframe": "topdown",
    "mtf": "topdown",
    "zones": "zone",
}
# A tag that covers others: a rule about "zones" is about balance zones and
# support or resistance zones, and a request for "the zones" asks for both.
TAG_IMPLIES: Final[dict[str, tuple[str, ...]]] = {
    "zone": ("balance_zone", "support_resistance"),
}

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


def canonical_tag(value: Any) -> str:
    """The vocabulary spelling of a tag (synonyms mapped); may still be unknown."""
    tag = str(value).strip().lower().replace(" ", "_")
    return TAG_SYNONYMS.get(tag, tag)


def _tag(value: Any, *, strict: bool = True) -> str:
    tag = canonical_tag(value)
    if tag in TASK_TAGS:
        return tag
    if strict or not _TAG.match(tag):
        raise ScopeError(
            f"unknown task tag {value!r}; use one of: {', '.join(TASK_TAGS)}"
            " (or leave task_tags empty)"
        )
    return tag


def expand_tags(tags: Iterable[str]) -> set[str]:
    """``tags`` plus the tags they cover (``zone`` covers balance and S/R zones)."""
    out = set(tags)
    for tag in list(out):
        out.update(TAG_IMPLIES.get(tag, ()))
    return out


def _one(key: str, value: Any, *, strict: bool = True) -> str:
    try:
        if key == "symbols":
            return normalise_symbol(str(value))
        if key == "exchanges":
            return normalise_exchange(str(value))
    except ValueError as exc:
        raise ScopeError(str(exc)) from exc
    if key == "timeframes":
        return _timeframe(value)
    return _tag(value, strict=strict)


def normalise_scope(raw: Any, *, strict: bool = True) -> dict[str, list[str]]:
    """The canonical scope dict (sorted, deduplicated lists). Raises ScopeError.

    ``strict`` False keeps unknown task tags (for rows saved earlier).
    """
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
        cleaned = sorted({_one(key, v, strict=strict) for v in merged[key]})
        if len(cleaned) > MAX_SCOPE_VALUES:
            raise ScopeError(f"at most {MAX_SCOPE_VALUES} {key} in a scope")
        out[key] = cleaned
    return out


def stored_scope(raw: Any) -> dict[str, list[str]]:
    """A scope read back from a row; never raises.

    Synonym tags are mapped to the vocabulary and unknown ones kept, so an
    old row keeps its narrow scope; only an unreadable row reads as global.
    """
    try:
        return normalise_scope(raw, strict=False)
    except ScopeError:
        return empty_scope()


def scopes_overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two scopes can apply to the same chart and task.

    Per dimension, an empty list matches anything; otherwise the lists must
    intersect (task tags through :func:`expand_tags`).
    """
    for key in SCOPE_KEYS:
        left, right = set(a.get(key) or []), set(b.get(key) or [])
        if not left or not right:
            continue
        if key == "task_tags":
            left, right = expand_tags(left), expand_tags(right)
        if not left & right:
            return False
    return True


def is_global(scope: Mapping[str, Any]) -> bool:
    return not any(scope.get(key) for key in SCOPE_KEYS)


def describe(scope: Mapping[str, Any]) -> str:
    """A short human label: "RELIANCE, W, tags: balance_zone" or "global"."""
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
    with task tags still applies (it just earns no tag points). Tags match
    through :func:`expand_tags` on both sides, so a ``balance_zone`` rule
    applies to "mark the zones" and a ``zone`` rule to "mark the balance zone".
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
        if key == "task_tags":
            overlap = expand_tags(values) & expand_tags(wanted[key])
            # Expansion must not inflate the score past the item's own tags.
            points = min(len(overlap), len(values))
        else:
            overlap = values & wanted[key]
            points = 1
        if overlap:
            score += WEIGHTS[key] * points
        elif key == "task_tags" and not tags_filter:
            continue
        else:
            return None
    return score
