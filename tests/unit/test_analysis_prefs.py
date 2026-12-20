"""Analysis prefs: defaults, bounds, storage in app_settings, the effective stack."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.db.repositories import settings as settings_repo
from app.services.analysis.prefs import (
    PREFS_KEY,
    AnalysisPrefs,
    effective_stack,
    get_analysis_prefs,
    reset_analysis_prefs,
    save_analysis_prefs,
)
from app.services.settings_service import SettingsService


def test_defaults() -> None:
    prefs = AnalysisPrefs()
    assert prefs.swing_method == "pivot"
    assert (prefs.pivot_left, prefs.pivot_right) == (3, 3)
    assert prefs.zigzag_mode == "atr"
    assert (prefs.atr_period, prefs.adx_period) == (14, 14)
    assert prefs.adx_trend_threshold < prefs.adx_strong_threshold
    assert prefs.balance_min_bars == 8 and prefs.balance_min_touches == 2
    assert prefs.topdown_stack is None
    assert [i.name for i in prefs.preferred_indicators] == ["ema", "ema", "rsi"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pivot_left", 0),
        ("pivot_right", 51),
        ("zigzag_pct", 0),
        ("zigzag_atr_mult", 25),
        ("atr_period", 0),
        ("balance_min_bars", 2),
        ("balance_min_touches", 0),
        ("balance_merge_max_height_factor", 0.5),
        ("analysis_bars", 10),
        ("topdown_bars", 5000),
        ("swing_method", "fractal"),
        ("zigzag_mode", "ticks"),
        ("topdown_stack", []),
        ("topdown_stack", ["D", "D"]),
        ("topdown_stack", ["Q"]),  # needs OpenAlgo's local database
        ("topdown_stack", ["bad code!"]),
        ("topdown_stack", [str(i) + "m" for i in range(1, 10)]),
    ],
)
def test_bounds(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        AnalysisPrefs.model_validate({field: value})


def test_adx_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValidationError):
        AnalysisPrefs(adx_trend_threshold=40, adx_strong_threshold=30)


def test_stack_accepts_custom_codes_and_the_1h_display_spelling() -> None:
    prefs = AnalysisPrefs(topdown_stack=["M", "W", "2D", "D", "75m", "1H"])
    assert prefs.topdown_stack == ["M", "W", "2D", "D", "75m", "1h"]


def test_preferred_indicators_are_validated() -> None:
    prefs = AnalysisPrefs(preferred_indicators=[{"name": "SuperTrend", "params": {"period": 10}}])
    assert prefs.preferred_indicators[0].name == "supertrend"
    with pytest.raises(ValidationError):
        AnalysisPrefs(preferred_indicators=[{"name": "rm -rf"}])
    with pytest.raises(ValidationError):
        AnalysisPrefs(preferred_indicators=[{"name": "ema"}] * 11)


def test_get_returns_defaults_when_unset(db: Session) -> None:
    assert get_analysis_prefs(db) == AnalysisPrefs()


def test_save_and_get_round_trip(db: Session) -> None:
    saved = save_analysis_prefs(db, {"pivot_left": 5, "topdown_stack": ["W", "D", "1H"]})
    assert saved.pivot_left == 5 and saved.topdown_stack == ["W", "D", "1h"]
    again = get_analysis_prefs(db)
    assert again == saved
    # A second save keeps earlier changes.
    assert save_analysis_prefs(db, {"pivot_right": 4}).pivot_left == 5


def test_save_refuses_bad_values_and_writes_nothing(db: Session) -> None:
    with pytest.raises(ValidationError):
        save_analysis_prefs(db, {"pivot_left": 0})
    with pytest.raises(ValueError, match="unknown analysis preference"):
        save_analysis_prefs(db, {"pivot_strength": 3})
    assert settings_repo.get_value(db, PREFS_KEY) is None


def test_invalid_stored_row_falls_back_to_defaults(db: Session) -> None:
    settings_repo.set_value(db, PREFS_KEY, {"pivot_left": -4})
    db.commit()
    assert get_analysis_prefs(db) == AnalysisPrefs()


def test_unknown_stored_keys_are_ignored(db: Session) -> None:
    settings_repo.set_value(db, PREFS_KEY, {"pivot_left": 6, "retired_option": True})
    db.commit()
    assert get_analysis_prefs(db).pivot_left == 6


def test_reset(db: Session) -> None:
    save_analysis_prefs(db, {"pivot_left": 7})
    assert reset_analysis_prefs(db) == AnalysisPrefs()
    assert get_analysis_prefs(db) == AnalysisPrefs()


def test_effective_stack_falls_back_to_the_saved_default_stack(db: Session) -> None:
    assert effective_stack(db, AnalysisPrefs()) == ["M", "W", "D", "1h"]
    SettingsService().set(db, "default_tf_stack", ["W", "D"])
    assert effective_stack(db, AnalysisPrefs()) == ["W", "D"]
    assert effective_stack(db, AnalysisPrefs(topdown_stack=["D", "15m"])) == ["D", "15m"]


def test_stack_codes_are_canonicalised() -> None:
    # Codes the old pattern accepted but the top-down ordering could not read.
    prefs = AnalysisPrefs(topdown_stack=["M", "W", "1d", "60min"])
    assert prefs.topdown_stack == ["M", "W", "D", "1h"]
    assert AnalysisPrefs(topdown_stack=["5min", "120m"]).topdown_stack == ["5m", "2h"]


@pytest.mark.parametrize("stack", [["D", "1d"], ["1h", "60m"], ["xyz"], ["0m"], ["90D"]])
def test_stack_refuses_bad_or_duplicate_canonical_codes(stack: list[str]) -> None:
    with pytest.raises(ValidationError):
        AnalysisPrefs(topdown_stack=stack)
