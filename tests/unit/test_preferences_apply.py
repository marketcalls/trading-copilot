"""Preference changes: validated patches to analysis_prefs, bounds, undo."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.services.analysis.prefs import get_analysis_prefs, save_analysis_prefs
from app.services.learning import preferences
from app.services.learning.preferences import PreferenceError


def test_validate_normalises_and_expands_aliases(db: Session) -> None:
    cleaned = preferences.validate_changes(
        db,
        {
            "pivot_strength": 4,
            "stack": ["W", "1H"],
            "preferred_indicators": [
                {"name": "EMA", "params": {"period": 20}},
                {"name": "ema", "params": {"period": 50}},
            ],
        },
    )
    assert cleaned["pivot_left"] == cleaned["pivot_right"] == 4
    assert cleaned["topdown_stack"] == ["W", "1h"]
    assert cleaned["preferred_indicators"][0] == {"name": "ema", "params": {"period": 20}}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({}, "at least one field"),
        ({"leverage": 3}, "unknown analysis preference"),
        ({"balance_min_bars": 1}, "balance_min_bars"),
        ({"pivot_left": 51}, "pivot_left"),
        ({"balance_touch_tolerance_atr": -1}, "balance_touch_tolerance_atr"),
        ({"adx_trend_threshold": 50, "adx_strong_threshold": 40}, "adx_strong_threshold"),
        ({"topdown_stack": ["W", "W"]}, "duplicate"),
    ],
)
def test_bounds_and_unknown_fields_are_refused(
    db: Session, changes: dict[str, object], message: str
) -> None:
    with pytest.raises(PreferenceError, match=message):
        preferences.validate_changes(db, changes)
    assert get_analysis_prefs(db).pivot_left == 3  # nothing written


def test_apply_keeps_previous_and_undo_restores(db: Session) -> None:
    result = preferences.apply_changes(db, {"balance_min_touches": 3, "balance_min_bars": 12})
    assert result["previous"] == {"balance_min_touches": 2, "balance_min_bars": 8}
    assert result["applied"] == {"balance_min_touches": 3, "balance_min_bars": 12}
    prefs = get_analysis_prefs(db)
    assert (prefs.balance_min_touches, prefs.balance_min_bars) == (3, 12)

    outcome = preferences.undo(db, result)
    assert outcome == {"restored": {"balance_min_touches": 2, "balance_min_bars": 8}, "skipped": []}
    assert get_analysis_prefs(db).balance_min_touches == 2


def test_undo_skips_fields_changed_since(db: Session) -> None:
    result = preferences.apply_changes(db, {"balance_min_touches": 3, "pivot_left": 5})
    save_analysis_prefs(db, {"pivot_left": 7})  # the user changed it again in Settings
    outcome = preferences.undo(db, result)
    assert outcome["restored"] == {"balance_min_touches": 2}
    assert outcome["skipped"] == ["pivot_left"]
    assert get_analysis_prefs(db).pivot_left == 7


def test_preview_and_is_current(db: Session) -> None:
    rows = preferences.preview(db, {"pivot_left": 6})
    assert rows == [{"field": "pivot_left", "from": 3, "to": 6}]
    assert not preferences.is_current(db, {"pivot_left": 6})
    preferences.apply_changes(db, {"pivot_left": 6})
    assert preferences.is_current(db, {"pivot_left": 6})


def test_describe_fields_reports_bounds(db: Session) -> None:
    fields = {f["field"]: f for f in preferences.describe_fields(db)}
    assert fields["pivot_left"]["ge"] == 1 and fields["pivot_left"]["le"] == 50
    assert fields["pivot_left"]["current"] == 3
    assert "preferred_indicators" in fields
