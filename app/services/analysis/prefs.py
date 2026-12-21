"""Saved parameters of the analysis tools (``app_settings`` key ``analysis_prefs``).

Pivot strength, zigzag threshold, balance tolerances, how many touches make
a zone, the top-down stack and the preferred indicators are judgement calls
that the user, and later approved memories and skills, tune per market. So
none of them is a constant in the tools: every tool takes an
``AnalysisPrefs`` and the facades load it from here on every call.

Reads fall back to the defaults when the row is missing or no longer
validates (as SettingsService and chart_settings do), so a bad row can never
stop the agent; writes are validated, so a bad value never reaches the table.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.orm import Session

from app.core.markets import DB_ONLY_INTERVALS, normalise_tf_code
from app.db.repositories import settings as settings_repo
from app.services.settings_service import SettingsService
from app.services.timeframe_rules import parse_timeframe

logger = logging.getLogger(__name__)

PREFS_KEY: Final = "analysis_prefs"
MAX_STACK: Final = 8
MAX_PREFERRED_INDICATORS: Final = 10

_TF_CODE: Final = re.compile(r"^[A-Za-z0-9]{1,16}$")
_INDICATOR_NAME: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class IndicatorPref(BaseModel):
    """One preferred indicator: a catalogue name and its parameters."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    params: dict[str, int | float | str | bool] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip().lower()
        if not _INDICATOR_NAME.match(value):
            raise ValueError("indicator name must be a catalogue name such as ema or rsi")
        return value

    @field_validator("params")
    @classmethod
    def _params(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > 12:
            raise ValueError("at most 12 parameters per indicator")
        return value


def _default_indicators() -> list[IndicatorPref]:
    return [
        IndicatorPref(name="ema", params={"period": 20}),
        IndicatorPref(name="ema", params={"period": 50}),
        IndicatorPref(name="rsi", params={"period": 14}),
    ]


class AnalysisPrefs(BaseModel):
    """Every tunable of the analysis tools, with defaults and bounds."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    # Swings.
    swing_method: Literal["pivot", "zigzag"] = "pivot"
    # Pivot strength: bars on each side a pivot must out-reach.
    pivot_left: int = Field(default=3, ge=1, le=50)
    pivot_right: int = Field(default=3, ge=1, le=50)
    # Keep highs and lows alternating (two highs in a row keep the higher).
    pivot_alternate: bool = True
    zigzag_mode: Literal["percent", "atr"] = "atr"
    zigzag_pct: float = Field(default=3.0, gt=0, le=50)
    zigzag_atr_mult: float = Field(default=2.0, gt=0, le=20)
    # Two swings of one kind closer than this are "equal" (double top, etc.).
    equal_tolerance_atr: float = Field(default=0.1, ge=0, le=2)
    equal_tolerance_pct: float = Field(default=0.05, ge=0, le=5)  # without ATR
    max_swings_reported: int = Field(default=12, ge=2, le=200)

    # Volatility and trend strength (SDK indicators via indicator_service).
    atr_period: int = Field(default=14, ge=1, le=500)
    adx_period: int = Field(default=14, ge=1, le=500)
    adx_trend_threshold: float = Field(default=20.0, ge=1, le=99)
    adx_strong_threshold: float = Field(default=40.0, ge=2, le=100)
    # A close beyond the last opposing swing (below the last HL in an
    # uptrend) cancels the trend structure.
    trend_break_check: bool = True

    # Balance zones.
    balance_mode: Literal["atr", "percent"] = "atr"
    balance_max_height_atr: float = Field(default=2.5, gt=0, le=50)
    balance_max_range_pct: float = Field(default=3.0, gt=0, le=50)
    balance_min_bars: int = Field(default=8, ge=3, le=1000)
    balance_min_touches: int = Field(default=2, ge=1, le=50)
    balance_touch_tolerance_atr: float = Field(default=0.25, ge=0, le=5)
    balance_touch_tolerance_pct: float = Field(default=0.2, ge=0, le=10)
    # After a touch, how far price must trade away from that edge before the
    # next touch counts (hysteresis; capped at half the zone height).
    balance_touch_reset_atr: float = Field(default=0.5, ge=0, le=10)
    balance_touch_reset_pct: float = Field(default=0.4, ge=0, le=20)  # without ATR
    balance_merge: bool = True
    balance_merge_gap_bars: int = Field(default=2, ge=0, le=100)
    balance_merge_max_height_factor: float = Field(default=1.5, ge=1, le=5)
    balance_break_buffer_atr: float = Field(default=0.0, ge=0, le=5)
    balance_max_zones: int = Field(default=5, ge=1, le=50)
    # What the zone edges are measured on: the bars' highs and lows ("wick")
    # or their closes ("close": the top is the highest close, the bottom the
    # lowest close, and the height is the range of closes).
    balance_edge_source: Literal["wick", "close"] = "wick"
    # What a touch is: a visit of the highs or lows with hysteresis ("wick"),
    # or a close within the touch tolerance of the edge ("close": every such
    # close counts once, as a trader counts weekly closes at a level).
    balance_touch_source: Literal["wick", "close"] = "wick"
    # Touches needed on each edge per timeframe (canonical codes such as W,
    # D, 1h), over balance_min_touches; for example {"W": 3}.
    balance_min_touches_by_tf: dict[str, int] = Field(default_factory=dict)
    # A zone must be at least this many touch tolerances tall (0: no
    # minimum). A zone barely taller than two tolerances has every bar at an
    # edge, so its touch count proves nothing.
    balance_min_height_tol: float = Field(default=0.0, ge=0, le=50)

    # Windows.
    analysis_bars: int = Field(default=300, ge=30, le=5000)
    topdown_bars: int = Field(default=150, ge=30, le=2000)
    # None means "the saved default_tf_stack" (M / W / D / 1H by default),
    # so the chart's top-down tabs and the agent agree unless told otherwise.
    topdown_stack: list[str] | None = None

    preferred_indicators: list[IndicatorPref] = Field(default_factory=_default_indicators)

    @field_validator("topdown_stack")
    @classmethod
    def _stack(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for raw in value:
            code = normalise_tf_code(str(raw))
            if not _TF_CODE.match(code):
                raise ValueError(f"invalid timeframe code: {code!r}")
            # Canonical spelling ("1d" -> D, "60min" -> 1h), so a saved stack
            # only ever holds codes the top-down summary can order and load.
            code = parse_timeframe(code).code
            if code in DB_ONLY_INTERVALS:
                raise ValueError(f"{code} needs OpenAlgo's local database and cannot be analysed")
            if code in cleaned:
                raise ValueError(f"duplicate timeframe: {code}")
            cleaned.append(code)
        if not 1 <= len(cleaned) <= MAX_STACK:
            raise ValueError(f"stack must have between 1 and {MAX_STACK} timeframes")
        return cleaned

    @field_validator("balance_min_touches_by_tf")
    @classmethod
    def _touches_by_tf(cls, value: dict[str, int]) -> dict[str, int]:
        if len(value) > MAX_STACK * 2:
            raise ValueError(f"at most {MAX_STACK * 2} timeframes in balance_min_touches_by_tf")
        cleaned: dict[str, int] = {}
        for raw, count in value.items():
            code = normalise_tf_code(str(raw))
            if not _TF_CODE.match(code):
                raise ValueError(f"invalid timeframe code: {code!r}")
            code = parse_timeframe(code).code
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 50:
                raise ValueError(f"min touches for {code} must be a whole number from 1 to 50")
            cleaned[code] = count
        return cleaned

    def min_touches_for(self, timeframe: str | None) -> int:
        """Touches needed on each edge of a zone on ``timeframe``."""
        if timeframe and self.balance_min_touches_by_tf:
            try:
                code = parse_timeframe(normalise_tf_code(str(timeframe))).code
            except ValueError:
                return self.balance_min_touches
            return self.balance_min_touches_by_tf.get(code, self.balance_min_touches)
        return self.balance_min_touches

    @field_validator("preferred_indicators")
    @classmethod
    def _indicators(cls, value: list[IndicatorPref]) -> list[IndicatorPref]:
        if len(value) > MAX_PREFERRED_INDICATORS:
            raise ValueError(f"at most {MAX_PREFERRED_INDICATORS} preferred indicators")
        return value

    @model_validator(mode="after")
    def _thresholds(self) -> AnalysisPrefs:
        if self.adx_strong_threshold <= self.adx_trend_threshold:
            raise ValueError("adx_strong_threshold must be above adx_trend_threshold")
        return self


def get_analysis_prefs(db: Session) -> AnalysisPrefs:
    """The saved prefs, or the defaults if none are saved or the row is invalid."""
    raw = settings_repo.get_value(db, PREFS_KEY)
    if raw is None:
        return AnalysisPrefs()
    try:
        return AnalysisPrefs.model_validate(raw)
    except ValidationError:
        logger.warning("Stored setting %s is invalid; using the defaults", PREFS_KEY)
        return AnalysisPrefs()


def apply_overrides(saved: AnalysisPrefs, overrides: Mapping[str, Any] | None) -> AnalysisPrefs:
    """``saved`` with per-call (or per-skill) overrides, validated and never stored.

    A touch count given without per-timeframe counts holds on every
    timeframe: the saved ``balance_min_touches_by_tf`` would otherwise
    replace it (effective_prefs) without the caller knowing. Live calls
    (resolve_prefs) and skill replay use this one rule, so a replayed skill
    measures what the same skill does in a live turn. Raises
    ValidationError.
    """
    if not overrides:
        return saved
    merged = {**saved.model_dump(), **dict(overrides)}
    if "balance_min_touches" in overrides and "balance_min_touches_by_tf" not in overrides:
        merged["balance_min_touches_by_tf"] = {}
    return AnalysisPrefs.model_validate(merged)


# What a value reads as when the settings around it leave it unused (an ATR
# multiple in percent mode, a pivot strength with zigzag swings).
UNUSED: Final = "(unused)"
_BALANCE_ATR: Final = frozenset(
    {"balance_max_height_atr", "balance_touch_tolerance_atr", "balance_touch_reset_atr"}
)
_BALANCE_PCT: Final = frozenset(
    {"balance_max_range_pct", "balance_touch_tolerance_pct", "balance_touch_reset_pct"}
)
_PIVOT: Final = frozenset({"pivot_left", "pivot_right", "pivot_alternate"})
_ZIGZAG: Final = frozenset({"zigzag_mode", "zigzag_pct", "zigzag_atr_mult"})


def effective_value(prefs: AnalysisPrefs, key: str, timeframe: str | None = None) -> Any:
    """What ``key`` actually does in ``prefs`` on ``timeframe``.

    Several fields depend on another one: the touch count on a timeframe is
    the per-timeframe entry when there is one, an ATR multiple is unused in
    percent mode, and pivot or zigzag settings are unused with the other
    swing method. Comparing these values (not only field names) tells when
    an override of one key changes the effect of another.
    """
    if key == "balance_min_touches":
        return prefs.min_touches_for(timeframe)
    if key == "balance_min_touches_by_tf":
        # Only its entry for this timeframe does anything; on a timeframe
        # without one the count is balance_min_touches, which this key does
        # not set.
        by_tf = prefs.balance_min_touches_by_tf or {}
        if not timeframe or not by_tf:
            return UNUSED
        try:
            code = parse_timeframe(normalise_tf_code(str(timeframe))).code
        except ValueError:
            return UNUSED
        return by_tf.get(code, UNUSED)
    if key in _BALANCE_ATR and prefs.balance_mode != "atr":
        return UNUSED
    if key in _BALANCE_PCT and prefs.balance_mode != "percent":
        return UNUSED
    if key in _PIVOT and prefs.swing_method != "pivot":
        return UNUSED
    if key in _ZIGZAG:
        if prefs.swing_method != "zigzag":
            return UNUSED
        if key == "zigzag_pct" and prefs.zigzag_mode != "percent":
            return UNUSED
        if key == "zigzag_atr_mult" and prefs.zigzag_mode != "atr":
            return UNUSED
    value = getattr(prefs, key, None)
    return value.model_dump() if isinstance(value, BaseModel) else value


def save_analysis_prefs(db: Session, changes: Mapping[str, Any]) -> AnalysisPrefs:
    """Validate the changed fields over the current prefs and store them.

    Raises pydantic ValidationError (nothing is written then). Unknown keys
    are refused rather than silently dropped, so a typo in a memory or skill
    edit is reported instead of lost.
    """
    unknown = sorted(set(changes) - set(AnalysisPrefs.model_fields))
    if unknown:
        raise ValueError(f"unknown analysis preference: {', '.join(unknown)}")
    current = get_analysis_prefs(db)
    merged = AnalysisPrefs.model_validate({**current.model_dump(), **dict(changes)})
    settings_repo.set_value(db, PREFS_KEY, merged.model_dump(mode="json"))
    db.commit()
    return merged


def reset_analysis_prefs(db: Session) -> AnalysisPrefs:
    """Forget the saved prefs (back to the defaults)."""
    settings_repo.delete_value(db, PREFS_KEY)
    db.commit()
    return AnalysisPrefs()


def effective_stack(
    db: Session, prefs: AnalysisPrefs, settings_service: SettingsService | None = None
) -> list[str]:
    """The top-down stack to analyse: the prefs' own, else the saved default stack."""
    if prefs.topdown_stack:
        return list(prefs.topdown_stack)
    return list((settings_service or SettingsService()).default_tf_stack(db))
