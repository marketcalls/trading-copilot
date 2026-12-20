"""Phase 3 review fixes on the server: hostile numbers, bar windows, provenance.

Each test guards one confirmed review finding (the number in the docstring).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.db.models import Symbol
from app.db.repositories import users as users_repo
from app.services.chart import annotation_service as service_module
from app.services.chart import chart_settings
from app.services.chart.annotation_service import AnnotationService
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.errors import ChartValidationError, GeometryError
from app.services.chart.geometry import BarSeries, parse_points, snap_human_points, snap_to_tick
from app.services.chart.symbols import SymbolService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars
from tests.unit.test_annotation_service import FakeIndicators, FakeSymbols

BARS = daily_bars(200)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def user_id(db: Session) -> int:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


def _service(ohlcv: FakeOhlcv | None = None) -> AnnotationService:
    return AnnotationService(
        ohlcv or FakeOhlcv(BARS),
        symbols=SymbolService(FakeSymbols(), clock=lambda: after_last(BARS)),
        indicators=FakeIndicators(),
        clock=lambda: after_last(BARS),
    )


def _hline(index: int, price: Any = None, **extra: Any) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": "support",
        "points": [{"time": bar["time"], "price": bar["low"] if price is None else price}],
        **extra,
    }


def _trendline(first: int, second: int) -> dict[str, Any]:
    a, b = BARS[first], BARS[second]
    return {
        "tool": "trendline",
        "semantic": "trend_up",
        "points": [{"time": a["time"], "price": a["low"]}, {"time": b["time"], "price": b["low"]}],
    }


# Finding 4: hostile or hallucinated numbers never escape as a 500.


def test_huge_prices_and_big_ints_are_validation_errors() -> None:
    with pytest.raises(ChartValidationError):
        snap_to_tick(1e27, 0.05)
    with pytest.raises(ChartValidationError):
        parse_points("hline", [{"time": 1_700_000_000, "price": 10**400}])
    with pytest.raises(ChartValidationError):
        parse_points("hline", [{"time": 10**400, "price": 100.0}])
    with pytest.raises(ChartValidationError):
        parse_points("hline", [{"time": 1_700_000_000, "price": 2e12}])
    # Ordinary prices still snap exactly.
    assert snap_to_tick(101.03, 0.05) == 101.05
    assert snap_to_tick(83.12345, 0.0025) == 83.1225


def test_one_absurd_item_is_rejected_and_the_others_are_created(db: Session, user_id: int) -> None:
    service = _service()
    items = [_hline(150), _hline(151), _hline(152, price=1e27), _hline(153, price=10**400)]
    result = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", items))
    assert len(result["created"]) == 2
    assert [r["index"] for r in result["rejected"]] == [2, 3]
    assert all(r["error_type"] == "invalid_request" for r in result["rejected"])


def test_an_unexpected_item_error_becomes_a_rejected_entry(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = service_module.validate_proposal
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(service_module, "validate_proposal", flaky)
    result = run(
        _service().propose(
            db, user_id, "RELIANCE", "NSE", "D", [_hline(150), _hline(151), _hline(152)]
        )
    )
    assert len(result["created"]) == 2
    (rejected,) = result["rejected"]
    assert rejected["index"] == 1 and rejected["error_type"] == "internal_error"
    assert "boom" not in rejected["error"]


def test_edit_with_an_absurd_price_is_a_validation_error(db: Session, user_id: int) -> None:
    service = _service()
    created = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline(150)]))["created"][0]
    with pytest.raises(ChartValidationError):
        run(
            service.edit(
                db, user_id, created["id"], 1, [{"time": BARS[150]["time"], "price": 1e27}]
            )
        )


# Findings 1, 10 and 23 (server side): untouched anchors are kept as stored.


def test_an_untouched_anchor_is_kept_even_far_outside_any_loaded_window(
    db: Session, user_id: int
) -> None:
    service = _service()
    created = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_trendline(40, 190)]))[
        "created"
    ][0]
    old = created["points"]
    moved = [dict(old[0]), {"time": BARS[190]["time"], "price": old[1]["price"] + 5}]
    edited = run(service.edit(db, user_id, created["id"], 1, moved))
    assert edited["points"][0] == old[0]
    event = service.events(db, user_id, created["id"])[-1]
    first, second = event["diff"]["points"]
    assert first["delta_time_bars"] == 0 and first["delta_price"] == 0
    assert second["delta_time_bars"] == 0 and second["delta_price"] == pytest.approx(5.0)


def test_a_moved_anchor_beyond_the_newest_bar_is_refused_not_clamped(
    db: Session, user_id: int
) -> None:
    service = _service()
    created = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_trendline(150, 195)]))[
        "created"
    ][0]
    future = BARS[-1]["time"] + 10 * 86400
    with pytest.raises(GeometryError, match="after the newest bar"):
        run(
            service.edit(
                db, user_id, created["id"], 1,
                [dict(created["points"][0]), {"time": future, "price": 1000.0}],
            )
        )  # fmt: skip


def test_snap_human_points_keeps_unchanged_points_verbatim() -> None:
    series = BarSeries(BARS[100:120])
    kept = {"time": BARS[10]["time"], "price": 990.0, "price_source": "tool"}
    out = snap_human_points(
        "trendline",
        [
            {"time": kept["time"], "price": 990.0},
            {"time": BARS[110]["time"] + 60, "price": 1001.02},
        ],
        series,
        0.05,
        unchanged={0: kept},
    )
    assert out[0] == kept
    assert out[1] == {"time": BARS[110]["time"], "price": 1001.0, "price_source": "human"}


# Findings 9 and 26: bar windows are bounded.


def test_an_anchor_before_the_history_floor_is_refused_without_a_fetch(
    db: Session, user_id: int
) -> None:
    ohlcv = FakeOhlcv(BARS)
    service = _service(ohlcv)
    created = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline(150)]))["created"][0]
    calls = len(ohlcv.calls)
    with pytest.raises(GeometryError, match="before the oldest history"):
        run(service.edit(db, user_id, created["id"], 1, [{"time": 1, "price": 100.0}]))
    assert len(ohlcv.calls) == calls
    result = run(
        service.propose(db, user_id, "RELIANCE", "NSE", "D", [
            {"tool": "hline", "semantic": "support", "points": [{"time": 1, "price": 100.0}]},
        ])
    )  # fmt: skip
    assert result["rejected"][0]["error_type"] == "invalid_geometry"
    assert len(ohlcv.calls) == calls


def test_line_tools_load_bars_around_each_anchor_not_the_whole_span(
    db: Session, user_id: int
) -> None:
    ohlcv = FakeOhlcv(BARS)
    service = _service(ohlcv)
    run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_trendline(10, 190)]))
    spans = [(c["from_ts"], c["to_ts"]) for c in ohlcv.calls]
    assert len(spans) == 2
    gap = BARS[190]["time"] - BARS[10]["time"]
    assert all(hi - lo < gap / 2 for lo, hi in spans)


def test_anchor_span_is_capped_by_a_saved_setting(db: Session, user_id: int) -> None:
    chart_settings.save_tolerances(db, {"max_anchor_span_bars": 20})
    result = run(_service().propose(db, user_id, "RELIANCE", "NSE", "D", [_trendline(10, 190)]))
    (rejected,) = result["rejected"]
    assert rejected["hints"]["max_anchor_span_bars"] == 20


def test_fetch_windows_per_propose_call_are_budgeted(db: Session, user_id: int) -> None:
    chart_settings.save_tolerances(db, {"max_fetch_windows": 2})
    ohlcv = FakeOhlcv(BARS)
    items = [_hline(i) for i in (20, 60, 100, 140)]
    result = run(_service(ohlcv).propose(db, user_id, "RELIANCE", "NSE", "D", items))
    assert len(result["created"]) == 2
    assert {r["index"] for r in result["rejected"]} == {2, 3}
    assert all("max_fetch_windows" in r["hints"] for r in result["rejected"])
    assert len(ohlcv.calls) == 2


# Finding 7: an annotation always shows on its own timeframe.


def test_visible_on_always_includes_the_annotation_timeframe(db: Session, user_id: int) -> None:
    service = _service()
    result = run(
        service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline(150, visible_on=["W"])])
    )
    created = result["created"][0]
    assert created["visible_on"] == ["D", "W"]
    listed = service.list_annotations(db, user_id, "RELIANCE", "NSE", "D")
    assert [a["id"] for a in listed] == [created["id"]]


# Demo lookback stays inside the chart's default window (finding 1).


def test_demo_lookback_is_capped_to_the_charts_default_window(db: Session, user_id: int) -> None:
    from app.services.ohlcv_service import default_range

    ohlcv = FakeOhlcv(BARS)
    run(_service(ohlcv).demo_proposals(db, user_id, "RELIANCE", "NSE", "M"))
    start = default_range("M", after_last(BARS))[0]
    assert ohlcv.calls[0]["from_ts"] >= start


# Finding 6: a blank symbol answer never wipes a known tick.


def test_a_refresh_without_a_tick_keeps_the_cached_tick(db: Session) -> None:
    clock = {"now": datetime(2026, 12, 1, tzinfo=UTC)}
    source = FakeSymbols(tick=0.1)
    symbols = SymbolService(source, clock=lambda: clock["now"])
    settings = ChartTolerances(symbol_ttl_hours=1)
    assert run(symbols.tick_size(db, "RELIANCE", "NSE", settings)) == 0.1
    fetched = db.get(Symbol, ("RELIANCE", "NSE")).fetched_at
    clock["now"] += timedelta(hours=2)
    source.tick = None
    assert run(symbols.tick_size(db, "RELIANCE", "NSE", settings)) == 0.1
    row = db.get(Symbol, ("RELIANCE", "NSE"))
    assert row.tick_size == 0.1
    # Still stale, so the next call asks OpenAlgo again.
    assert row.fetched_at == fetched
    run(symbols.tick_size(db, "RELIANCE", "NSE", settings))
    assert source.calls == 3
