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


# Acceptance fixes D5 and D10: the teacher's close-based balance rules and a
# preference for short answers can be approved as preference changes.


def test_close_based_balance_rules_are_valid_preference_changes(db: Session) -> None:
    from app.services.analysis.service import resolve_prefs

    changes = {
        "balance_edge_source": "close",
        "balance_touch_source": "close",
        "balance_touch_tolerance_atr": 0.25,
        "balance_touches_by_tf": {"w": 3},
    }
    cleaned = preferences.validate_changes(db, changes)
    assert cleaned["balance_min_touches_by_tf"] == {"W": 3}
    result = preferences.apply_changes(db, changes)
    prefs = get_analysis_prefs(db)
    assert prefs.balance_edge_source == "close" and prefs.balance_touch_source == "close"
    assert prefs.min_touches_for("W") == 3
    # The overrides the Analyst tried in the acceptance run are now known parameters.
    assert resolve_prefs(db, {"balance_edge_source": "close"}).balance_edge_source == "close"
    preferences.undo(db, result)
    assert get_analysis_prefs(db).balance_edge_source == "wick"
    with pytest.raises(PreferenceError, match="balance_edge_source"):
        preferences.validate_changes(db, {"balance_edge_source": "body"})


def test_answer_style_is_a_preference_change_with_undo(db: Session) -> None:
    from app.services.settings_service import SettingsService

    fields = {f["field"]: f for f in preferences.describe_fields(db)}
    assert fields["answer_style"]["current"] == "structured_brief"
    assert "concise" in fields["answer_style"]["choices"]
    assert preferences.preview(db, {"answer_style": "Concise"}) == [
        {"field": "answer_style", "from": "structured_brief", "to": "concise"}
    ]
    result = preferences.apply_changes(db, {"answer_length": "concise"})
    assert SettingsService().get(db, "answer_style") == "concise"
    assert preferences.is_current(db, {"answer_style": "concise"})
    preferences.undo(db, result)
    assert SettingsService().get(db, "answer_style") == "structured_brief"
    with pytest.raises(PreferenceError, match="answer_style"):
        preferences.validate_changes(db, {"answer_style": "poetry"})


def test_a_per_call_min_touches_override_beats_the_saved_per_timeframe_value(
    db: Session,
) -> None:
    """A saved balance_min_touches_by_tf must not silently undo a per-call override."""
    from app.services.analysis.loader import Series, effective_prefs
    from app.services.analysis.service import resolve_prefs

    save_analysis_prefs(db, {"balance_min_touches_by_tf": {"W": 3}})
    series = Series(
        symbol="SBIN", exchange="NSE", timeframe="W", bars=[], atr={}, adx={}, intraday=False
    )
    saved = effective_prefs(resolve_prefs(db), series)
    assert saved.balance_min_touches == 3
    asked = effective_prefs(resolve_prefs(db, {"balance_min_touches": 2}), series)
    assert asked.balance_min_touches == 2
    # Both given: the per-timeframe value of the call wins for its timeframe.
    both = resolve_prefs(db, {"balance_min_touches": 2, "balance_min_touches_by_tf": {"W": 4}})
    assert effective_prefs(both, series).balance_min_touches == 4
    # The saved prefs are unchanged.
    assert get_analysis_prefs(db).balance_min_touches_by_tf == {"W": 3}
