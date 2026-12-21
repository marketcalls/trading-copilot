"""Analysis preferences panel (Settings, Analysis tab).

Routes (behind login; the POST needs the CSRF token):
    POST /settings/analysis        save ``analysis_prefs`` (validated as a whole)
    POST /settings/analysis/reset  served by the shared reset route in
                                   app/api/routes/settings_limits.py

Every tunable of the deterministic analysis tools (app/services/analysis/
prefs.py): pivot strength, zigzag, equal-swing tolerance, ATR and ADX, the
balance zone rules (minimum bars and touches, tolerances, merging), the
windows, the top-down stack and the preferred indicators. The same values are
changed by approved Phase 7 preference proposals, so the form always shows
what is saved now. The two list fields are edited as text:

- top-down stack: "M, W, D, 1h" (empty means the General tab's default stack);
- preferred indicators: "ema(period=20), ema(period=50), rsi(period=14)".
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_current_user, get_db
from app.api.routes.settings_panels import Codec, FieldParseError, Panel, save_panel
from app.db.models import User
from app.services.analysis import prefs as prefs_mod

router = APIRouter()

MAX_STACK_CHARS: Final = 120
MAX_INDICATOR_CHARS: Final = 600
_STACK_SPLIT: Final = re.compile(r"[\s,/]+")
# name(k=v, k=v) or a bare name; values are numbers, true/false or simple words.
_INDICATOR: Final = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]{0,63})\s*(?:\((.*)\))?\s*$")
_PARAM: Final = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]{0,63})\s*=\s*([A-Za-z0-9_.+-]{1,32})\s*$")


# Text codecs of the two list fields.


def stack_to_text(value: Sequence[str] | None) -> str:
    return ", ".join(value or [])


def parse_stack(text: str) -> list[str] | None:
    """ "M, W, D" -> ["M", "W", "D"]; empty -> None (use the default stack)."""
    codes = [token for token in _STACK_SPLIT.split(text.strip()) if token]
    if not codes:
        return None
    if len(codes) > prefs_mod.MAX_STACK:
        raise FieldParseError(f"At most {prefs_mod.MAX_STACK} timeframes.")
    return codes


def indicators_to_text(value: Sequence[Mapping[str, Any]] | None) -> str:
    parts = []
    for item in value or []:
        params = item.get("params") or {}
        inner = ", ".join(f"{k}={_value_text(v)}" for k, v in params.items())
        parts.append(f"{item.get('name')}({inner})" if inner else str(item.get("name")))
    return ", ".join(parts)


def _value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _split_top_level(text: str) -> list[str]:
    """Split on commas outside parentheses ("ema(period=20), rsi" -> two items)."""
    items: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text:
        if ch == "(":
            depth += 1
            if depth > 1:
                raise FieldParseError("Nested parentheses are not allowed.")
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise FieldParseError("A closing parenthesis has no opening one.")
        if ch == "," and depth == 0:
            items.append("".join(current))
            current = []
        else:
            current.append(ch)
    if depth != 0:
        raise FieldParseError("A parenthesis is not closed.")
    items.append("".join(current))
    return [item for item in (i.strip() for i in items) if item]


def _param_value(raw: str) -> int | float | str | bool:
    lowered = raw.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        number = float(raw)
    except ValueError:
        return raw
    if number != number or number in (float("inf"), float("-inf")):
        raise FieldParseError(f"{raw[:16]} is not a usable number.")
    return number


def parse_indicators(text: str) -> list[dict[str, Any]]:
    """ "ema(period=20), rsi(period=14)" -> [{name, params}, ...]; empty -> []."""
    out: list[dict[str, Any]] = []
    for item in _split_top_level(text):
        match = _INDICATOR.match(item)
        if match is None:
            raise FieldParseError(f"Write each indicator as name(param=value): {item[:40]}")
        name, inner = match.group(1).lower(), match.group(2)
        params: dict[str, Any] = {}
        for raw in (inner or "").split(","):
            if not raw.strip():
                continue
            param = _PARAM.match(raw)
            if param is None:
                raise FieldParseError(f"Write parameters as name=value: {raw.strip()[:40]}")
            params[param.group(1).lower()] = _param_value(param.group(2))
        out.append({"name": name, "params": params})
    if len(out) > prefs_mod.MAX_PREFERRED_INDICATORS:
        raise FieldParseError(f"At most {prefs_mod.MAX_PREFERRED_INDICATORS} indicators.")
    return out


def touches_to_text(value: Mapping[str, int] | None) -> str:
    return ", ".join(f"{code}={count}" for code, count in (value or {}).items())


def parse_touches(text: str) -> dict[str, int]:
    """ "W=3, D=2" -> {"W": 3, "D": 2}; empty -> {} (no per-timeframe minimum)."""
    out: dict[str, int] = {}
    for item in (i.strip() for i in text.split(",")):
        if not item:
            continue
        code, sep, raw = item.partition("=")
        code, raw = code.strip(), raw.strip()
        if not sep or not code or not raw.isdigit():
            raise FieldParseError(
                f"Write each entry as timeframe=touches, for example W=3: {item[:40]}"
            )
        out[code] = int(raw)
    return out


def _save(db: Session, changes: Mapping[str, Any]) -> prefs_mod.AnalysisPrefs:
    return prefs_mod.save_analysis_prefs(db, changes)


def _reset(db: Session) -> None:
    prefs_mod.reset_analysis_prefs(db)


ANALYSIS: Final = Panel(
    key="analysis",
    title="Analysis preferences",
    intro="Parameters of the deterministic analysis tools the Analyst calls (swings, trend, "
    "balance zones, top-down). Approved preference proposals change the same values; a "
    "skill being followed overrides them for one answer only.",
    action="/settings/analysis",
    model=prefs_mod.AnalysisPrefs,
    fields=(
        ("swing_method", "Swing method", "Pivots (bars on each side) or a zigzag."),
        ("pivot_left", "Pivot strength, left (bars)", "Bars before a pivot it must out-reach."),
        ("pivot_right", "Pivot strength, right (bars)", "Bars after a pivot that confirm it."),
        ("pivot_alternate", "Alternate highs and lows", "Two highs in a row keep the higher."),
        ("zigzag_mode", "Zigzag mode", "Reversal measured in ATR or in percent."),
        ("zigzag_pct", "Zigzag reversal (%)", "Used in percent mode."),
        ("zigzag_atr_mult", "Zigzag reversal (ATR)", "Used in ATR mode."),
        ("equal_tolerance_atr", "Equal swings (ATR)", "Closer than this counts as equal."),
        ("equal_tolerance_pct", "Equal swings (%)", "Used when ATR is not available."),
        ("max_swings_reported", "Swings reported", "Most recent swings listed per call."),
        ("atr_period", "ATR period", "Volatility unit for tolerances."),
        ("adx_period", "ADX period", "Trend strength."),
        ("adx_trend_threshold", "ADX trend threshold", "At or above: trending."),
        ("adx_strong_threshold", "ADX strong threshold", "Must be above the trend threshold."),
        ("trend_break_check", "Check trend breaks", "A close beyond the last swing ends it."),
        ("balance_mode", "Balance zone height", "Measured in ATR or in percent."),
        ("balance_max_height_atr", "Largest zone height (ATR)", "In ATR mode."),
        ("balance_max_range_pct", "Largest zone height (%)", "In percent mode."),
        ("balance_min_bars", "Minimum bars in a zone", "Shorter ranges are not zones."),
        ("balance_min_touches", "Minimum touches per edge", "Touches each edge needs."),
        ("balance_touch_tolerance_atr", "Touch tolerance (ATR)", "How close counts as a touch."),
        ("balance_touch_tolerance_pct", "Touch tolerance (%)", "Used when ATR is not available."),
        ("balance_touch_reset_atr", "Touch reset (ATR)", "Move away before the next touch."),
        ("balance_touch_reset_pct", "Touch reset (%)", "Used when ATR is not available."),
        ("balance_merge", "Merge nearby zones", "Overlapping zones become one."),
        ("balance_merge_gap_bars", "Merge gap (bars)", "Largest gap between merged zones."),
        ("balance_merge_max_height_factor", "Merge height factor", "Merged zone height limit."),
        ("balance_break_buffer_atr", "Break buffer (ATR)", "A close this far out is a break."),
        ("balance_max_zones", "Zones reported", "Most recent zones listed per call."),
        (
            "balance_edge_source",
            "Zone edges measured on",
            "wick: highest high and lowest low. close: highest and lowest close.",
        ),
        (
            "balance_touch_source",
            "Touches counted on",
            "wick: visits of the highs and lows. close: every close within the tolerance.",
        ),
        (
            "balance_min_touches_by_tf",
            "Minimum touches per timeframe",
            "For example W=3, D=2. Empty uses the minimum above for every timeframe.",
        ),
        (
            "balance_min_height_tol",
            "Minimum zone height (tolerances)",
            "0 means no minimum. For example 3: a zone at least 3 touch tolerances tall.",
        ),
        ("analysis_bars", "Bars analysed", "History one analysis call reads."),
        ("topdown_bars", "Bars per top-down timeframe", "History per timeframe."),
        (
            "topdown_stack",
            "Top-down stack",
            "Highest first, for example M, W, D, 1h. Empty uses the default stack "
            "of the General tab.",
        ),
        (
            "preferred_indicators",
            "Preferred indicators",
            "For example ema(period=20), ema(period=50), rsi(period=14). Empty means none.",
        ),
    ),
    load=prefs_mod.get_analysis_prefs,
    save=_save,
    reset=_reset,
    tab="analysis",
    sections=(
        (
            "Swings",
            (
                "swing_method",
                "pivot_left",
                "pivot_right",
                "pivot_alternate",
                "zigzag_mode",
                "zigzag_pct",
                "zigzag_atr_mult",
                "equal_tolerance_atr",
                "equal_tolerance_pct",
                "max_swings_reported",
            ),
        ),
        (
            "Volatility and trend",
            (
                "atr_period",
                "adx_period",
                "adx_trend_threshold",
                "adx_strong_threshold",
                "trend_break_check",
            ),
        ),
        (
            "Balance zones",
            (
                "balance_mode",
                "balance_max_height_atr",
                "balance_max_range_pct",
                "balance_min_bars",
                "balance_min_touches",
                "balance_touch_tolerance_atr",
                "balance_touch_tolerance_pct",
                "balance_touch_reset_atr",
                "balance_touch_reset_pct",
                "balance_merge",
                "balance_merge_gap_bars",
                "balance_merge_max_height_factor",
                "balance_break_buffer_atr",
                "balance_max_zones",
                "balance_edge_source",
                "balance_touch_source",
                "balance_min_touches_by_tf",
                "balance_min_height_tol",
            ),
        ),
        (
            "Windows and indicators",
            ("analysis_bars", "topdown_bars", "topdown_stack", "preferred_indicators"),
        ),
    ),
    codecs={
        "topdown_stack": Codec(stack_to_text, parse_stack, MAX_STACK_CHARS),
        "preferred_indicators": Codec(indicators_to_text, parse_indicators, MAX_INDICATOR_CHARS),
        "balance_min_touches_by_tf": Codec(touches_to_text, parse_touches, MAX_STACK_CHARS),
    },
)


@router.post("/settings/analysis")
async def save_analysis(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the analysis preferences (validated as a whole)."""
    return await save_panel(request, db, ANALYSIS)
