"""Timeframe discovery: flattening intervals() and storing rows."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.db.repositories import timeframes as timeframes_repo
from app.services import timeframe_service
from app.services.settings_service import SettingsService
from tests.fixtures.fake_openalgo import load_fixture

SAMPLE = load_fixture("intervals_sample.json")["data"]


def test_flatten_docs_sample_in_canonical_order() -> None:
    flat = timeframe_service.flatten_intervals(SAMPLE)
    assert flat.codes == ["1m", "3m", "5m", "10m", "15m", "30m", "1h", "D"]
    assert flat.rejected == []


def test_flatten_rejects_unknown_misgrouped_and_db_only_codes() -> None:
    flat = timeframe_service.flatten_intervals(
        {
            "seconds": ["1s", "7s"],
            "minutes": ["15m", "5m", "5m", "4m", "D"],
            "hours": ["1h", "1H"],
            "days": ["D"],
            "weeks": ["W"],
            "months": ["M", "Q"],
        }
    )
    assert flat.codes == ["1s", "5m", "15m", "1h", "D", "W", "M"]
    assert set(flat.rejected) == {"7s", "4m", "1H", "Q"}


def test_flatten_tolerates_missing_groups() -> None:
    assert timeframe_service.flatten_intervals({"days": ["D"]}).codes == ["D"]


def test_apply_discovery_adds_resampled_w_and_m(db: Session) -> None:
    prefs = SettingsService()
    result = timeframe_service.apply_discovery(db, SAMPLE, prefs)
    assert result.resampled_codes == ["W", "M"]
    assert result.missing_from_stack == []  # M, W, D and 1h all resolve

    rows = {row.code: row for row in timeframes_repo.list_all(db)}
    assert rows["1h"].display == "1H"
    assert (rows["1h"].unit, rows["1h"].multiplier) == ("hour", 1)
    assert rows["D"].source == "broker" and rows["D"].base_code is None
    assert rows["W"].source == "resampled" and rows["W"].base_code == "D"
    assert rows["M"].source == "resampled" and rows["M"].available
    assert rows["M"].rule_json is None and rows["M"].session_anchor is None
    ordered = [row.code for row in timeframes_repo.list_all(db)]
    assert ordered == ["1m", "3m", "5m", "10m", "15m", "30m", "1h", "D", "W", "M"]


def test_rediscovery_marks_vanished_unavailable_and_reports_stack(db: Session) -> None:
    prefs = SettingsService()
    timeframe_service.apply_discovery(db, SAMPLE, prefs)
    smaller = {"minutes": ["5m"], "days": ["D"], "hours": []}
    result = timeframe_service.apply_discovery(db, smaller, prefs)
    rows = {row.code: row for row in timeframes_repo.list_all(db)}
    assert not rows["1h"].available and not rows["1m"].available
    assert rows["5m"].available and rows["D"].available
    assert result.missing_from_stack == ["1h"]
    assert result.marked_unavailable == 6


def test_broker_w_and_m_are_still_resampled_from_d(db: Session) -> None:
    """Broker W and M go stale in the cache, so they are always built from D."""
    prefs = SettingsService()
    with_periods = {**SAMPLE, "weeks": ["W"], "months": ["M"]}
    result = timeframe_service.apply_discovery(db, with_periods, prefs)
    assert result.resampled_codes == ["W", "M"]
    assert "W" not in result.broker_codes and "M" not in result.broker_codes
    for code in ("W", "M"):
        row = timeframes_repo.get_by_code(db, code)
        assert row is not None and row.source == "resampled" and row.base_code == "D"


def test_old_broker_w_row_is_converted_to_resampled(db: Session) -> None:
    prefs = SettingsService()
    timeframes_repo.upsert(db, "W", display="W", unit="week", multiplier=1, source="broker")
    db.commit()
    timeframe_service.apply_discovery(db, {**SAMPLE, "weeks": ["W"]}, prefs)
    weekly = timeframes_repo.get_by_code(db, "W")
    assert weekly is not None and weekly.source == "resampled" and weekly.available


def test_discovery_never_overwrites_custom_rows(db: Session) -> None:
    """A Phase 2 custom timeframe survives the broker starting to offer its code."""
    prefs = SettingsService()
    rule = {"base": "1h", "count": 2}
    timeframes_repo.upsert(
        db,
        "2h",
        display="2H custom",
        unit="hour",
        multiplier=2,
        source="custom",
        base_code="1h",
        rule_json=rule,
        session_anchor="09:15",
    )
    db.commit()
    result = timeframe_service.apply_discovery(db, {**SAMPLE, "hours": ["1h", "2h"]}, prefs)
    assert result.kept_custom == ["2h"]
    assert "2h" not in timeframe_service.missing_stack_codes(db, ["2h"])
    row = timeframes_repo.get_by_code(db, "2h")
    assert row is not None
    assert (row.source, row.base_code, row.rule_json, row.session_anchor) == (
        "custom",
        "1h",
        rule,
        "09:15",
    )
    assert row.display == "2H custom"


def test_missing_stack_codes_is_empty_before_discovery(db: Session) -> None:
    assert timeframe_service.missing_stack_codes(db, ["M", "W", "D", "1h"]) == []
    timeframe_service.apply_discovery(db, {"days": ["D"]}, SettingsService())
    assert timeframe_service.missing_stack_codes(db, ["M", "W", "D", "1h"]) == ["1h"]


def test_no_daily_means_resampled_rows_unavailable(db: Session) -> None:
    prefs = SettingsService()
    result = timeframe_service.apply_discovery(db, {"minutes": ["1m"]}, prefs)
    assert result.resampled_codes == []
    weekly = timeframes_repo.get_by_code(db, "W")
    assert weekly is not None and not weekly.available
    assert set(result.missing_from_stack) == {"M", "W", "D", "1h"}


def test_stack_status_resolves_custom_stack(db: Session) -> None:
    prefs = SettingsService()
    timeframe_service.apply_discovery(db, SAMPLE, prefs)
    prefs.set(db, "default_tf_stack", ["D", "1H", "4h"])
    entries = timeframe_service.stack_status(db, prefs)
    assert [(e.code, e.display, e.available) for e in entries] == [
        ("D", "D", True),
        ("1h", "1H", True),
        ("4h", "4H", False),
    ]
