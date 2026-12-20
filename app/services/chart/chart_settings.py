"""Saved chart preferences: geometry tolerances and demo-proposal parameters.

Both live in ``app_settings`` (keys ``chart_tolerances`` and ``chart_demo``)
so the user can tune them without a code change, which is the point: how
far a proposed price may sit from the bars is a judgement call, not a
constant. Reads fall back to the defaults below when a row is missing or no
longer validates, exactly as SettingsService does for its keys; writes are
validated so a bad value never reaches the table.

The top-down stack is not here: it is the existing ``default_tf_stack``
preference of SettingsService (M / W / D / 1H by default).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.db.repositories import settings as settings_repo

logger = logging.getLogger(__name__)

TOLERANCES_KEY: Final = "chart_tolerances"
DEMO_KEY: Final = "chart_demo"


class ChartTolerances(BaseModel):
    """How strictly proposed anchors are checked against the bars.

    A price passes when it lies inside the anchor bar's [low, high] widened
    by ``max(price_tolerance_ticks * tick, close * price_tolerance_pct / 100)``.
    Zone edges are checked against the whole span the zone covers with the
    zone percentage, and text notes (which sit above or below bars) with the
    looser text percentage.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    price_tolerance_pct: float = Field(default=0.25, ge=0, le=20)
    price_tolerance_ticks: int = Field(default=2, ge=0, le=10_000)
    zone_tolerance_pct: float = Field(default=0.5, ge=0, le=20)
    text_tolerance_pct: float = Field(default=5.0, ge=0, le=50)
    # Used when OpenAlgo has no tick size for the instrument (or is offline).
    default_tick_size: float = Field(default=0.05, gt=0, le=1000)
    # How many nearest valid bar times a rejection lists.
    hint_count: int = Field(default=3, ge=1, le=10)
    # Instrument reference data is refreshed after this many hours.
    symbol_ttl_hours: int = Field(default=168, ge=1, le=24 * 365)
    # ATR period behind delta_atr in edit diffs.
    diff_atr_period: int = Field(default=14, ge=1, le=500)
    # Widest a drawing may be, in bars of its timeframe (first to last
    # anchor, and for an edit the old and the new anchors together). Only
    # zones need every bar in between loaded, but no drawing should make the
    # server fetch years of history for one request.
    max_anchor_span_bars: int = Field(default=3000, ge=10, le=50_000)
    # Bar windows one propose call may load (each is one cached get_bars
    # call that can reach OpenAlgo). Items past the budget are rejected with
    # a hint to send them in another call, so one request cannot use up the
    # OpenAlgo rate limit for the rest of the app.
    max_fetch_windows: int = Field(default=24, ge=1, le=500)


class DemoSettings(BaseModel):
    """Parameters of the deterministic demo proposals (pivots and balance range)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    lookback_bars: int = Field(default=150, ge=30, le=2000)
    pivot_left: int = Field(default=3, ge=1, le=50)
    pivot_right: int = Field(default=3, ge=1, le=50)
    balance_min_bars: int = Field(default=6, ge=3, le=500)
    balance_max_range_pct: float = Field(default=3.0, gt=0, le=50)
    max_swing_markers: int = Field(default=4, ge=0, le=20)


def _load[M: BaseModel](db: Session, key: str, model: type[M]) -> M:
    raw = settings_repo.get_value(db, key)
    if raw is None:
        return model()
    try:
        return model.model_validate(raw)
    except ValidationError:
        logger.warning("Stored setting %s is invalid; using the defaults", key)
        return model()


def _save[M: BaseModel](db: Session, key: str, model: type[M], changes: Mapping[str, Any]) -> M:
    current = _load(db, key, model)
    merged = model.model_validate({**current.model_dump(), **dict(changes)})
    settings_repo.set_value(db, key, merged.model_dump(mode="json"))
    db.commit()
    return merged


def load_tolerances(db: Session) -> ChartTolerances:
    return _load(db, TOLERANCES_KEY, ChartTolerances)


def save_tolerances(db: Session, changes: Mapping[str, Any]) -> ChartTolerances:
    """Validate and store changed tolerance fields (raises pydantic ValidationError)."""
    return _save(db, TOLERANCES_KEY, ChartTolerances, changes)


def load_demo(db: Session) -> DemoSettings:
    return _load(db, DEMO_KEY, DemoSettings)


def save_demo(db: Session, changes: Mapping[str, Any]) -> DemoSettings:
    return _save(db, DEMO_KEY, DemoSettings, changes)
