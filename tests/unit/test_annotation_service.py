"""AnnotationService: proposals, status machine, versions, events, edit diffs, demo."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.errors import GatewayError
from app.db.models import Annotation, Symbol
from app.db.repositories import users as users_repo
from app.services.chart import chart_settings, chart_state_service
from app.services.chart.annotation_service import AnnotationService
from app.services.chart.chart_settings import ChartTolerances
from app.services.chart.errors import (
    ChartValidationError,
    InvalidTransitionError,
    NotFoundError,
    VersionConflictError,
)
from app.services.chart.symbols import SymbolService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(200)
ATR = 10.0


class FakeSymbols:
    def __init__(self, tick: float | None = 0.05, fail: bool = False) -> None:
        self.tick = tick
        self.fail = fail
        self.calls = 0

    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise GatewayError("connection_error", "offline")
        return {"symbol": symbol, "exchange": exchange, "tick_size": self.tick, "lot_size": 1}


class FakeIndicators:
    """compute_indicator stand-in: a constant ATR on every bar."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    async def compute_indicator(
        self,
        db: Any,
        symbol: str,
        exchange: str,
        timeframe: str,
        name: str,
        params: Any,
        from_ts: Any,
        to_ts: Any,
    ) -> dict[str, Any]:
        self.calls.append({"name": name, "params": params, "from": from_ts, "to": to_ts})
        if self.fail:
            raise RuntimeError("no ATR today")
        times = [b["time"] for b in BARS if from_ts - 30 * 86400 <= b["time"] <= to_ts]
        return {"time": times, "outputs": {"atr": [ATR] * len(times)}}


@pytest.fixture
def user_id(db: Session) -> int:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


def _service(indicators: Any = None, symbols: FakeSymbols | None = None) -> AnnotationService:
    return AnnotationService(
        FakeOhlcv(BARS),
        symbols=SymbolService(symbols or FakeSymbols(), clock=lambda: after_last(BARS)),
        indicators=indicators if indicators is not None else FakeIndicators(),
        clock=lambda: after_last(BARS),
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _hline(index: int = 150, semantic: str = "support", **extra: Any) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": semantic,
        "points": [{"time": bar["time"], "price": bar["low"]}],
        **extra,
    }


def _propose_one(db: Session, user_id: int, service: AnnotationService, **extra: Any) -> dict:
    result = run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline(**extra)]))
    assert result["rejected"] == []
    return result["created"][0]


# Proposals.


def test_propose_creates_an_agent_proposal_with_an_event(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service, label="Support")
    assert created["status"] == "proposed" and created["author"] == "agent"
    assert created["version"] == 1
    assert created["timeframe"] == "D"
    point = created["points"][0]
    assert point["price"] == round(round(BARS[150]["low"] / 0.05) * 0.05, 2)
    events = service.events(db, user_id, created["id"])
    assert [(e["kind"], e["actor"]) for e in events] == [("proposed", "agent")]
    assert events[0]["before"] is None and events[0]["after"]["status"] == "proposed"


def test_bad_items_are_rejected_with_hints_while_good_ones_are_created(
    db: Session, user_id: int
) -> None:
    bar = BARS[120]
    day = exchanges.ist_date(bar["time"])
    utc_midnight = int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())
    items = [
        _hline(),
        {
            "tool": "hline",
            "semantic": "support",
            "points": [{"time": utc_midnight, "price": bar["low"]}],
        },
        _hline(semantic="demand"),
        {
            "tool": "hline",
            "semantic": "support",
            "points": [{"time": bar["time"], "price": bar["high"] * 2}],
        },
        "not an object",
        {**_hline(), "space": "viewport"},
    ]
    result = run(_service().propose(db, user_id, "reliance", "nse", "D", items))
    assert len(result["created"]) == 1
    rejected = {r["index"]: r for r in result["rejected"]}
    assert set(rejected) == {1, 2, 3, 4, 5}
    assert rejected[1]["error_type"] == "invalid_geometry"
    assert rejected[1]["hints"]["nearest_bar_times"][0]["time"] == bar["time"]
    assert "demand" in rejected[2]["error"]
    assert rejected[3]["hints"]["allowed"][1] < bar["high"] * 2
    assert "space" in rejected[5]["error"]


@pytest.mark.parametrize(
    ("symbol", "items"),
    [("RELIANCE", []), ("RELIANCE", "x"), ("BAD SYMBOL!", [{}]), ("RELIANCE", [{}] * 51)],
)
def test_request_level_errors(db: Session, user_id: int, symbol: str, items: Any) -> None:
    with pytest.raises(ChartValidationError):
        run(_service().propose(db, user_id, symbol, "NSE", "D", items))


def test_source_is_bounded_plain_json(db: Session, user_id: int) -> None:
    service = _service()
    with pytest.raises(ChartValidationError):
        run(
            service.propose(
                db, user_id, "RELIANCE", "NSE", "D", [_hline()], source={"evidence": "x" * 20000}
            )
        )
    with pytest.raises(ChartValidationError):
        run(service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline()], source="model"))
    result = run(
        service.propose(db, user_id, "RELIANCE", "NSE", "D", [_hline()],
                        source={"model": "gpt", "run_id": "r1", "evidence": {"pivots": 3},
                                "other": 1})
    )  # fmt: skip
    assert result["created"][0]["source"] == {
        "model": "gpt",
        "run_id": "r1",
        "evidence": {"pivots": 3},
    }


def test_draw_annotations_is_the_agent_name_for_propose() -> None:
    assert AnnotationService.draw_annotations is AnnotationService.propose


# Status machine and versions.


def test_accept_reject_and_reconsider(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    accepted = service.accept(db, user_id, created["id"], 1)
    assert (accepted["status"], accepted["version"]) == ("accepted", 2)
    with pytest.raises(InvalidTransitionError) as info:
        service.accept(db, user_id, created["id"], 2)
    assert info.value.current["status"] == "accepted"
    rejected = service.reject(db, user_id, created["id"], 2, reason="  too far\x00 from the low ")
    assert (rejected["status"], rejected["version"]) == ("rejected", 3)
    back = service.accept(db, user_id, created["id"], 3)
    assert back["status"] == "accepted"
    events = service.events(db, user_id, created["id"])
    assert [e["kind"] for e in events] == ["proposed", "accepted", "rejected", "accepted"]
    assert events[2]["reason"] == "too far from the low"
    assert (
        events[2]["before"]["status"] == "accepted" and events[2]["after"]["status"] == "rejected"
    )
    assert all(e["actor"] == "human" for e in events[1:])


def test_stale_version_is_a_conflict_carrying_the_current_annotation(
    db: Session, user_id: int
) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    service.accept(db, user_id, created["id"], 1)
    with pytest.raises(VersionConflictError) as info:
        service.reject(db, user_id, created["id"], 1)
    assert info.value.current["version"] == 2
    assert info.value.current["status"] == "accepted"


@pytest.mark.parametrize("version", [True, -1, "1", None, 1.0])
def test_version_must_be_a_whole_number(db: Session, user_id: int, version: Any) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    with pytest.raises(ChartValidationError):
        service.accept(db, user_id, created["id"], version)


def test_concurrent_writer_loses_with_a_conflict(
    db: Session, user_id: int, session_factory: sessionmaker[Session]
) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    db.get(Annotation, created["id"])  # this session now holds version 1
    with session_factory() as other:
        service.accept(other, user_id, created["id"], 1)
    # The first session still believes version 1; the conditional UPDATE fails.
    with pytest.raises(VersionConflictError) as info:
        service.reject(db, user_id, created["id"], 1)
    assert info.value.current is not None and info.value.current["version"] == 2


def test_other_users_annotations_are_not_found(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    with pytest.raises(NotFoundError):
        service.accept(db, user_id + 1, created["id"], 1)
    with pytest.raises(NotFoundError):
        service.get(db, user_id, "no-such-id")


# Edits.


def test_edit_snaps_records_a_diff_and_marks_edited(db: Session, user_id: int) -> None:
    indicators = FakeIndicators()
    service = _service(indicators)
    created = _propose_one(db, user_id, service)
    before = created["points"][0]
    target = BARS[152]
    edited = run(
        service.edit(db, user_id, created["id"], 1,
                     [{"time": target["time"] + 3600, "price": before["price"] + 5.013}])
    )  # fmt: skip
    assert edited["status"] == "edited" and edited["version"] == 2
    point = edited["points"][0]
    assert point["time"] == target["time"]  # snapped to the nearest bar
    assert point["price"] == round(before["price"] + 5.0, 2)
    assert point["price_source"] == "human"

    (event,) = [e for e in service.events(db, user_id, created["id"]) if e["kind"] == "edited"]
    assert event["actor"] == "human"
    assert event["before"]["points"][0]["time"] == before["time"]
    assert event["after"]["points"][0]["time"] == target["time"]
    (diff,) = event["diff"]["points"]
    assert diff["delta_time_bars"] == 2
    assert diff["delta_price"] == pytest.approx(5.0)
    assert diff["delta_price_pct"] == pytest.approx(5.0 / before["price"] * 100, rel=1e-5)
    assert diff["delta_atr"] == pytest.approx(0.5)
    assert event["diff"]["atr_period"] == 14
    assert indicators.calls[0]["name"] == "atr" and indicators.calls[0]["params"] == {"period": 14}


def test_atr_period_comes_from_settings(db: Session, user_id: int) -> None:
    chart_settings.save_tolerances(db, {"diff_atr_period": 21})
    indicators = FakeIndicators()
    service = _service(indicators)
    created = _propose_one(db, user_id, service)
    run(service.edit(db, user_id, created["id"], 1, [{"time": BARS[151]["time"], "price": 900.0}]))
    assert indicators.calls[0]["params"] == {"period": 21}


def test_delta_atr_is_null_when_atr_is_unavailable(db: Session, user_id: int) -> None:
    service = _service(FakeIndicators(fail=True))
    created = _propose_one(db, user_id, service)
    run(service.edit(db, user_id, created["id"], 1, [{"time": BARS[149]["time"], "price": 900.0}]))
    event = service.events(db, user_id, created["id"])[-1]
    assert event["diff"]["points"][0]["delta_atr"] is None
    assert event["diff"]["points"][0]["delta_time_bars"] == -1


def test_unmoved_points_keep_their_provenance(db: Session, user_id: int) -> None:
    service = _service()
    first, second = BARS[100], BARS[140]
    result = run(
        service.propose(db, user_id, "RELIANCE", "NSE", "D", [
            {"tool": "trendline", "semantic": "trend_up",
             "points": [{"time": first["time"], "price": first["low"]},
                        {"time": second["time"], "price": second["low"]}]},
        ])
    )  # fmt: skip
    created = result["created"][0]
    moved = [dict(created["points"][0]), {"time": BARS[145]["time"], "price": second["low"]}]
    edited = run(service.edit(db, user_id, created["id"], 1, moved))
    assert edited["points"][0] == created["points"][0]
    assert edited["points"][1]["price_source"] == "human"


def test_a_drag_that_changes_nothing_is_not_an_edit(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    same = run(service.edit(db, user_id, created["id"], 1, created["points"]))
    assert same["version"] == 1 and same["status"] == "proposed"
    assert [e["kind"] for e in service.events(db, user_id, created["id"])] == ["proposed"]


def test_edit_accepts_the_dragged_native_drawing(db: Session, user_id: int) -> None:
    from app.services.chart.adapter import to_native

    service = _service()
    created = _propose_one(db, user_id, service)
    drawing = to_native(created).drawing
    drawing["points"] = [{"time": BARS[155]["time"], "price": 950.0}]
    drawing["style"]["color"] = "#000000"  # ignored
    edited = run(service.edit(db, user_id, created["id"], 1, drawing=drawing))
    assert edited["points"][0]["time"] == BARS[155]["time"]


@pytest.mark.parametrize(
    "payload",
    [
        {"points": [{"time": 1, "price": 2, "space": "viewport"}]},
        {"points": [{"time": 1, "price": 2}], "drawing": {"viewportPoints": []}},
        {"points": None},
        {"points": [{"time": 1, "price": 2}, {"time": 3, "price": 4}]},
    ],
)
def test_hostile_or_malformed_edits_are_refused(
    db: Session, user_id: int, payload: dict[str, Any]
) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    with pytest.raises(ChartValidationError):
        run(
            service.edit(
                db, user_id, created["id"], 1, payload.get("points"), drawing=payload.get("drawing")
            )
        )
    assert service.get(db, user_id, created["id"])["version"] == 1


def test_a_rejected_drawing_cannot_be_edited(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    service.reject(db, user_id, created["id"], 1)
    with pytest.raises(InvalidTransitionError):
        run(service.edit(db, user_id, created["id"], 2, [{"time": BARS[10]["time"], "price": 1.0}]))


def test_accepted_drawing_can_be_corrected(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    service.accept(db, user_id, created["id"], 1)
    edited = run(
        service.edit(db, user_id, created["id"], 2, [{"time": BARS[150]["time"], "price": 999.0}])
    )
    assert edited["status"] == "edited"
    with pytest.raises(InvalidTransitionError):
        service.accept(db, user_id, created["id"], 3)  # edited already carries the approval


# Deletion and listing.


def test_delete_and_restore(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    deleted = service.delete(db, user_id, created["id"], 1)
    assert deleted["deleted"] is True and deleted["version"] == 2
    assert service.list_annotations(db, user_id, "RELIANCE", "NSE") == []
    with pytest.raises(NotFoundError):
        service.accept(db, user_id, created["id"], 2)
    restored = service.restore(db, user_id, created["id"], 2)
    assert restored["deleted"] is False
    assert [e["kind"] for e in service.events(db, user_id, created["id"])] == [
        "proposed", "deleted", "restored",
    ]  # fmt: skip


def test_clear_agent_removes_only_open_agent_proposals(db: Session, user_id: int) -> None:
    service = _service()
    keep = _propose_one(db, user_id, service)
    service.accept(db, user_id, keep["id"], 1)
    open_d = _propose_one(db, user_id, service)
    open_w = run(service.propose(db, user_id, "RELIANCE", "NSE", "W", [_hline()]))[
        "created"
    ]  # FakeOhlcv serves the same bars for any timeframe
    cleared = service.clear_agent(db, user_id, "RELIANCE", "NSE", "D")
    assert cleared == [open_d["id"]]
    remaining = {a["id"] for a in service.list_annotations(db, user_id, "RELIANCE", "NSE")}
    assert remaining == {keep["id"], open_w[0]["id"]}
    assert service.events(db, user_id, open_d["id"])[-1]["reason"] == "cleared"


def test_list_filters_by_visible_on_and_rejected(db: Session, user_id: int) -> None:
    service = _service()
    everywhere = _propose_one(db, user_id, service)
    daily_only = _propose_one(db, user_id, service, visible_on=["D", "1H"])
    gone = _propose_one(db, user_id, service)
    service.reject(db, user_id, gone["id"], 1)

    def ids(**kw: Any) -> list[str]:
        return [a["id"] for a in service.list_annotations(db, user_id, "RELIANCE", "NSE", **kw)]

    assert ids() == [everywhere["id"], daily_only["id"]]
    assert ids(timeframe="W") == [everywhere["id"]]
    assert ids(timeframe="1h") == [everywhere["id"], daily_only["id"]]
    assert gone["id"] in ids(include_rejected=True)
    assert service.get(db, user_id, daily_only["id"])["visible_on"] == ["D", "1h"]


def test_text_note_needs_text(db: Session, user_id: int) -> None:
    bar = BARS[150]
    note = {"tool": "text", "semantic": "note"}
    points = [{"time": bar["time"], "price": bar["high"]}]
    items = [{**note, "points": points}, {**note, "points": points, "label": "Watch the open"}]
    result = run(_service().propose(db, user_id, "RELIANCE", "NSE", "D", items))
    assert [r["index"] for r in result["rejected"]] == [0]
    assert result["created"][0]["label"] == "Watch the open"


# Demo proposals.


def test_demo_proposals_come_from_real_bars(db: Session, user_id: int) -> None:
    service = _service()
    result = run(service.demo_proposals(db, user_id, "RELIANCE", "NSE", "D"))
    assert result["rejected"] == []
    created = result["created"]
    tools = [a["tool"] for a in created]
    assert tools.count("hline") == 2 and "trendline" in tools and "swing" in tools
    times = {b["time"] for b in BARS}
    for annotation in created:
        assert annotation["author"] == "agent" and annotation["status"] == "proposed"
        assert annotation["source"]["model"] == "demo"
        assert all(p["time"] in times for p in annotation["points"])
    swings = [a for a in created if a["tool"] == "swing"]
    assert len(swings) <= chart_settings.DemoSettings().max_swing_markers
    assert all(a["label"] in ("HH", "HL", "LH", "LL", "SH", "SL") for a in swings)

    again = run(service.demo_proposals(db, user_id, "RELIANCE", "NSE", "D"))
    live = service.list_annotations(db, user_id, "RELIANCE", "NSE")
    assert {a["id"] for a in live} == {a["id"] for a in again["created"]}


def test_demo_parameters_are_validated(db: Session, user_id: int) -> None:
    with pytest.raises(ChartValidationError):
        run(_service().demo_proposals(db, user_id, "RELIANCE", "NSE", "D", {"pivot_left": 0}))


def test_demo_needs_enough_bars(db: Session, user_id: int) -> None:
    service = AnnotationService(FakeOhlcv(BARS[:3]), clock=lambda: after_last(BARS))
    with pytest.raises(ChartValidationError, match="not enough bars"):
        run(service.demo_proposals(db, user_id, "RELIANCE", "NSE", "D"))


# Chart state for the agent.


def test_get_chart_state_is_normalized(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    chart_state_service.save_state(
        db, user_id, "RELIANCE", "NSE", version=0, timeframe="1H", layout="topdown_grid"
    )
    state = service.get_chart_state(
        db, user_id, "RELIANCE", "NSE", topdown_stack=["M", "W", "D", "1h"]
    )
    assert state["timeframe"] == "1h" and state["layout"] == "topdown_grid"
    assert state["topdown_stack"] == ["M", "W", "D", "1h"]
    assert state["version"] == 1
    assert [a["id"] for a in state["annotations"]] == [created["id"]]
    assert "native" not in state["annotations"][0]
    assert state["indicators"] == []


# Tick sizes.


def test_tick_size_comes_from_openalgo_and_is_cached(db: Session) -> None:
    source = FakeSymbols(tick=0.0025)
    now = datetime(2026, 12, 16, tzinfo=UTC)
    symbols = SymbolService(source, clock=lambda: now)
    settings = ChartTolerances()
    assert run(symbols.tick_size(db, "USDINR26DECFUT", "CDS", settings)) == 0.0025
    assert run(symbols.tick_size(db, "USDINR26DECFUT", "CDS", settings)) == 0.0025
    assert source.calls == 1
    row = db.get(Symbol, ("USDINR26DECFUT", "CDS"))
    assert row is not None and row.tick_size == 0.0025


def test_stale_row_is_refreshed_and_kept_when_openalgo_is_down(db: Session) -> None:
    clock = {"now": datetime(2026, 12, 1, tzinfo=UTC)}
    source = FakeSymbols(tick=0.1)
    symbols = SymbolService(source, clock=lambda: clock["now"])
    settings = ChartTolerances(symbol_ttl_hours=1)
    assert run(symbols.tick_size(db, "X", "NSE", settings)) == 0.1
    clock["now"] += timedelta(hours=2)
    source.fail = True
    assert run(symbols.tick_size(db, "X", "NSE", settings)) == 0.1  # stale but known
    assert source.calls == 2


def test_default_tick_when_nothing_is_known(db: Session) -> None:
    settings = ChartTolerances(default_tick_size=0.25)
    assert run(SymbolService(FakeSymbols(fail=True)).tick_size(db, "Y", "NSE", settings)) == 0.25
    assert run(SymbolService(FakeSymbols(tick=None)).tick_size(db, "Z", "NSE", settings)) == 0.25
    assert run(SymbolService(None).tick_size(db, "W", "NSE", settings)) == 0.25


def test_events_are_rows_in_order(db: Session, user_id: int) -> None:
    service = _service()
    created = _propose_one(db, user_id, service)
    service.accept(db, user_id, created["id"], 1)
    rows = db.scalars(select(Annotation).where(Annotation.id == created["id"])).all()
    assert rows[0].version == 2
