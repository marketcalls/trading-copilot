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


def test_broker_w_replaces_resampled_and_back(db: Session) -> None:
    prefs = SettingsService()
    timeframe_service.apply_discovery(db, SAMPLE, prefs)
    with_weekly = {**SAMPLE, "weeks": ["W"]}
    result = timeframe_service.apply_discovery(db, with_weekly, prefs)
    assert result.resampled_codes == ["M"]
    assert timeframes_repo.get_by_code(db, "W").source == "broker"  # type: ignore[union-attr]

    timeframe_service.apply_discovery(db, SAMPLE, prefs)
    weekly = timeframes_repo.get_by_code(db, "W")
    assert weekly is not None and weekly.source == "resampled" and weekly.available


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
