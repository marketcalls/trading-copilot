"""Image tools: recording a reading, and the deterministic mapping onto real bars.

The mapping tests use plain bars, ATR and swings (no database); the tool
tests drive the bound tools as the agent would, against a real database and
fake bars, through to draw_annotations.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.db.models import Annotation, ImageReading
from app.services.attachments.mapping import (
    PRICE_SOURCE,
    MapInputs,
    MappingError,
    SwingPoint,
    map_markings,
    parse_time_est,
)
from app.services.attachments.service import AttachmentService, UploadedFile
from app.services.attachments.store import AttachmentStore
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.geometry import snap_to_tick
from tests.fixtures import image_files as files
from tests.fixtures.indicator_fakes import daily_bars
from tests.unit.test_agent_tools import BARS, call, make_env
from tests.unit.test_agent_tools import user_id as user_id

TICK = 0.05
TOL = ChartTolerances()


def _day(index: int) -> str:
    return exchanges.ist_date(BARS[index]["time"]).isoformat()


def _inputs(
    bars: list[dict[str, Any]] | None = None,
    *,
    atr: float | None = 10.0,
    swings: list[SwingPoint] | None = None,
) -> MapInputs:
    rows = bars or BARS
    return MapInputs(
        bars=rows,
        atr=[atr] * len(rows) if atr is not None else [],
        swings=swings or [],
        tick=TICK,
        tolerances=TOL,
        image_ref="abcd1234",
    )


def _on_tick(price: float) -> bool:
    return snap_to_tick(price, TICK) == price


# Time parsing.


def test_time_estimates_are_read_as_ist() -> None:
    assert parse_time_est(_day(100)) == BARS[100]["time"]
    assert parse_time_est(str(BARS[100]["time"])) == BARS[100]["time"]
    assert parse_time_est(BARS[100]["time"]) == BARS[100]["time"]
    with pytest.raises(MappingError):
        parse_time_est("last tuesday")
    with pytest.raises(MappingError):
        parse_time_est(True)
    with pytest.raises(MappingError):
        parse_time_est(5)  # 1970: not a chart date


# Mapping.


def test_level_snaps_to_a_real_bar_and_the_tick() -> None:
    bar = BARS[200]
    estimate = round((bar["high"] + bar["low"]) / 2 + 0.013, 3)
    candidates, failed = map_markings(
        [{"kind": "level", "label": "Support", "price_est": estimate, "time_est": _day(200)}],
        _inputs(),
    )
    assert failed == []
    item = candidates[0]
    point = item["candidate"]["points"][0]
    assert item["candidate"]["tool"] == "hline"
    assert point["time"] == bar["time"]
    assert point["price"] == snap_to_tick(estimate, TICK)
    assert _on_tick(point["price"])
    assert point["price_source"] == PRICE_SOURCE
    assert item["adjusted"] is False
    assert item["candidate"]["label"] == "Support"
    assert "Estimated from image abcd1234" in item["candidate"]["note"]


def test_a_weekend_date_snaps_to_the_nearest_bar() -> None:
    # Saturday after bar 200's Friday (or the nearest weekend day).
    friday = next(i for i in range(195, 205) if exchanges.ist_date(BARS[i]["time"]).weekday() == 4)
    saturday = exchanges.ist_date(BARS[friday]["time"]) + timedelta(days=1)
    price = BARS[friday]["close"]
    candidates, _ = map_markings(
        [{"kind": "level", "price_est": price, "time_est": saturday.isoformat()}], _inputs()
    )
    report = candidates[0]["snapped_times"][0]
    assert report["bar_time"] in {BARS[friday]["time"], BARS[friday + 1]["time"]}
    assert report["bars_off"] != 0
    assert report["bar_time"] in [b["time"] for b in BARS]


def test_a_price_outside_the_bar_is_moved_into_range_and_flagged() -> None:
    bar = BARS[150]
    estimate = bar["high"] * 1.10  # far above anything nearby
    candidates, _ = map_markings(
        [{"kind": "level", "price_est": estimate, "time_est": _day(150)}], _inputs()
    )
    item = candidates[0]
    price = item["candidate"]["points"][0]["price"]
    anchor = next(b for b in BARS if b["time"] == item["candidate"]["points"][0]["time"])
    allowed = max(TOL.price_tolerance_ticks * TICK, anchor["close"] * TOL.price_tolerance_pct / 100)
    assert item["adjusted"] is True
    assert anchor["low"] - allowed <= price <= anchor["high"] + allowed
    assert _on_tick(price)
    assert item["estimated_prices"] == [estimate]


def test_cross_check_reports_distance_from_the_nearest_swing() -> None:
    bar = BARS[120]
    swing_price = bar["high"]
    swings = [
        SwingPoint(BARS[100]["time"], 900.0, "low", "HL"),
        SwingPoint(bar["time"], swing_price, "high", "HH"),
    ]
    estimate = snap_to_tick(bar["high"] - 2.0, TICK)
    candidates, _ = map_markings(
        [{"kind": "level", "price_est": estimate, "time_est": _day(120)}],
        _inputs(atr=8.0, swings=swings),
    )
    check = candidates[0]["cross_check"][0]
    nearest = check["nearest_swing"]
    price = candidates[0]["candidate"]["points"][0]["price"]
    distance = price - swing_price
    assert nearest["price"] == swing_price
    assert nearest["label"] == "HH"
    assert nearest["distance"] == pytest.approx(distance, abs=1e-6)
    assert nearest["distance_pct"] == pytest.approx(distance / swing_price * 100, abs=1e-4)
    assert nearest["distance_atr"] == pytest.approx(distance / 8.0, abs=1e-3)
    assert check["atr"] == 8.0
    assert check["within_bar_range"] is True


def test_cross_check_without_atr_says_so() -> None:
    swings = [SwingPoint(BARS[50]["time"], BARS[50]["high"], "high")]
    candidates, _ = map_markings(
        [{"kind": "level", "price_est": BARS[50]["high"], "time_est": _day(50)}],
        _inputs(atr=None, swings=swings),
    )
    nearest = candidates[0]["cross_check"][0]["nearest_swing"]
    assert nearest["distance_atr"] is None
    assert candidates[0]["cross_check"][0]["atr"] is None


def test_zone_maps_to_two_real_bars_inside_the_span() -> None:
    start, end = 180, 190
    low = min(b["low"] for b in BARS[start : end + 1])
    high = max(b["high"] for b in BARS[start : end + 1])
    candidates, failed = map_markings(
        [
            {
                "kind": "zone",
                "label": "demand area",
                "price_range_est": [low + 1.01, high - 1.02],
                "time_range_est": [_day(start), _day(end)],
            }
        ],
        _inputs(),
    )
    assert failed == []
    candidate = candidates[0]["candidate"]
    top, bottom = candidate["points"]
    assert candidate["tool"] == "zone"
    assert candidate["semantic"] == "demand"
    assert (top["time"], bottom["time"]) == (BARS[start]["time"], BARS[end]["time"])
    assert top["price"] > bottom["price"]
    assert all(_on_tick(p["price"]) for p in candidate["points"])
    assert all(p["price_source"] == PRICE_SOURCE for p in candidate["points"])
    assert len(candidates[0]["cross_check"]) == 2


def test_zone_from_a_date_runs_to_the_newest_bar() -> None:
    candidates, _ = map_markings(
        [{"kind": "zone", "price_range_est": [990, 1010], "time_est": _day(240)}], _inputs()
    )
    points = candidates[0]["candidate"]["points"]
    assert points[1]["time"] == BARS[-1]["time"]


def test_trendline_keeps_its_direction_and_snaps_both_ends() -> None:
    candidates, failed = map_markings(
        [
            {
                "kind": "trendline",
                "price_range_est": [BARS[100]["low"], BARS[130]["low"]],
                "time_range_est": [_day(100), _day(130)],
            }
        ],
        _inputs(),
    )
    assert failed == []
    candidate = candidates[0]["candidate"]
    assert candidate["tool"] == "trendline"
    assert [p["time"] for p in candidate["points"]] == [BARS[100]["time"], BARS[130]["time"]]
    rising = BARS[130]["low"] > BARS[100]["low"]
    assert candidate["semantic"] == ("trend_up" if rising else "trend_down")


def test_labels_and_arrows_become_text_notes() -> None:
    candidates, _ = map_markings(
        [
            {"kind": "label", "label": "BOS", "time_est": _day(90)},
            {"kind": "arrow", "label": "breakout", "time_est": _day(91), "price_est": 1000},
        ],
        _inputs(),
    )
    assert [c["candidate"]["tool"] for c in candidates] == ["text", "text"]
    assert candidates[0]["candidate"]["points"][0]["price"] == snap_to_tick(BARS[90]["high"], TICK)
    assert candidates[1]["candidate"]["semantic"] == "observation"


def test_markings_that_cannot_be_mapped_are_reported_not_raised() -> None:
    candidates, failed = map_markings(
        [
            {"kind": "zone", "price_range_est": [1, 2]},  # no time
            {"kind": "label", "label": "x"},  # no time
            {"kind": "trendline", "price_range_est": [1, 2], "time_range_est": [_day(5), _day(5)]},
            {"kind": "level", "price_est": 1000.0},
        ],
        _inputs(),
    )
    assert [f["marking_index"] for f in failed] == [0, 1, 2]
    assert len(candidates) == 1 and candidates[0]["marking_index"] == 3


def test_intraday_estimates_snap_to_the_session_grid() -> None:
    start = exchanges.ist_day_start(datetime(2026, 3, 12, tzinfo=UTC).date()) + 9 * 3600 + 900
    bars = [
        {"time": start + i * 900, "open": 100, "high": 101, "low": 99, "close": 100.5}
        for i in range(20)
    ]
    candidates, _ = map_markings(
        [{"kind": "level", "price_est": 100.52, "time_est": "2026-03-12 10:20"}],
        _inputs(bars),
    )
    point = candidates[0]["candidate"]["points"][0]
    assert point["time"] in {b["time"] for b in bars}
    assert point["price"] == 100.5


def test_inputs_must_be_aligned() -> None:
    with pytest.raises(ValueError):
        MapInputs(bars=BARS, atr=[1.0], swings=[], tick=TICK, tolerances=TOL, image_ref="x")
    with pytest.raises(ValueError):
        MapInputs(
            bars=list(reversed(daily_bars(5))),
            atr=[],
            swings=[],
            tick=TICK,
            tolerances=TOL,
            image_ref="x",
        )


# The tools.


@pytest.fixture
def attached(db: Session, user_id: int, tmp_path: Path) -> tuple[AttachmentService, str]:
    service = AttachmentService(AttachmentStore(tmp_path / "uploads"))
    created, errors = service.create_many(
        db,
        user_id,
        [UploadedFile(name="marked.png", data=files.png())],
        captions=["my zones on the daily"],
        links={"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D"},
    )
    assert errors == []
    return service, created[0]["id"]


def _env(db: Session, user_id: int, service: AttachmentService, ids: list[str], sent: bool):
    env = make_env(db, user_id)
    env.attachment_service = service
    env.attachment_ids = ids
    env.attachments_sent = sent
    return env


def test_get_attachment_returns_metadata_without_paths(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    body = call(
        _env(db, user_id, service, [attachment_id], True),
        "get_attachment",
        attachment_id=attachment_id,
    )
    assert body["ok"] is True
    data = body["data"]
    assert data["caption"] == "my zones on the daily"
    assert data["symbol"] == "RELIANCE" and data["timeframe"] == "D"
    assert data["shown_to_you_this_turn"] is True
    text = json.dumps(body)
    assert "uploads" not in text and ".png" not in text and "/attachments/" not in text


def test_unknown_or_foreign_attachment_is_not_found(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    env = _env(db, user_id + 1, service, [], False)
    body = call(env, "get_attachment", attachment_id=attachment_id)
    assert body["ok"] is False
    assert "not found" in body["error"]["message"]


def test_record_is_refused_for_an_image_not_shown_this_turn(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    env = _env(db, user_id, service, [attachment_id], False)  # blind model
    body = call(
        env,
        "record_image_markings",
        attachment_id=attachment_id,
        markings=[{"kind": "level", "price_est": 1000}],
    )
    assert body["ok"] is False
    assert "not shown to you" in body["error"]["message"]
    assert db.scalars(select(ImageReading)).first() is None


def test_record_validates_markings(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    env = _env(db, user_id, service, [attachment_id], True)
    bad_zone = call(
        env, "record_image_markings", attachment_id=attachment_id, markings=[{"kind": "zone"}]
    )
    assert bad_zone["ok"] is False
    bad_time = call(
        env,
        "record_image_markings",
        attachment_id=attachment_id,
        markings=[{"kind": "level", "price_est": 1000, "time_est": "sometime"}],
    )
    assert bad_time["ok"] is False and "not a date" in bad_time["error"]["message"]


def test_record_describe_map_then_draw_keeps_estimated_image(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    env = _env(db, user_id, service, [attachment_id], True)
    zone_low = min(b["low"] for b in BARS[200:211]) + 1.0
    zone_high = max(b["high"] for b in BARS[200:211]) - 1.0
    recorded = call(
        env,
        "record_image_markings",
        attachment_id=attachment_id,
        summary="A demand zone and a support level drawn by hand.",
        markings=[
            {
                "kind": "zone",
                "label": "demand",
                "price_range_est": [zone_low, zone_high],
                "time_range_est": [_day(200), _day(210)],
                "confidence": "high",
            },
            {
                "kind": "level",
                "label": "support",
                "price_est": BARS[230]["low"] + 0.37,
                "time_est": _day(230),
                "confidence": "medium",
            },
        ],
    )
    assert recorded["ok"] is True, recorded
    described = call(env, "describe_image", attachment_id=attachment_id)
    assert described["data"]["reading"]["summary"].startswith("A demand zone")
    assert len(described["data"]["reading"]["markings"]) == 2
    assert described["data"]["reading"]["model"] == "chatgpt_plan/plan-alpha"

    mapped = call(env, "map_image_to_chart", attachment_id=attachment_id)
    assert mapped["ok"] is True, mapped
    data = mapped["data"]
    assert (data["symbol"], data["exchange"], data["timeframe"]) == ("RELIANCE", "NSE", "D")
    assert data["failed"] == []
    bar_times = {b["time"] for b in BARS}
    items = [c["candidate"] for c in data["candidates"]]
    for item in items:
        for point in item["points"]:
            assert point["time"] in bar_times
            assert point["price_source"] == "estimated_image"
            assert _on_tick(point["price"])

    drawn = call(env, "draw_annotations", annotations=items)
    assert drawn["ok"] is True, drawn
    assert drawn["data"]["rejected"] == []
    rows = db.scalars(select(Annotation)).all()
    assert len(rows) == 2
    for row in rows:
        assert row.status == "proposed"
        assert {p["price_source"] for p in row.points} == {"estimated_image"}


def test_map_needs_a_reading_first(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    service, attachment_id = attached
    body = call(
        _env(db, user_id, service, [attachment_id], True),
        "map_image_to_chart",
        attachment_id=attachment_id,
    )
    assert body["ok"] is False
    assert "record_image_markings" in body["error"]["message"]


def test_image_tool_results_never_count_as_evidence(
    db: Session,
    user_id: int,
    attached: tuple[AttachmentService, str],
) -> None:
    from app.agents.tool_kinds import kind_of

    for name in ("get_attachment", "describe_image", "record_image_markings", "map_image_to_chart"):
        assert kind_of(name) == "action"
    service, attachment_id = attached
    env = _env(db, user_id, service, [attachment_id], True)
    call(env, "get_attachment", attachment_id=attachment_id)
    assert env.evidence_ids() == []
