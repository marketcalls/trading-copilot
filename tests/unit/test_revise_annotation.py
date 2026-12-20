"""revise_annotation: each change kind, validation failures with hints, actor and instruction."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.agents.env import ToolEnv, bind_tool
from app.agents.results import ToolResultStore
from app.agents.tools import ALL_TOOLS, corrections
from app.db.models import AnnotationEvent
from app.db.models.lesson import Lesson, LessonItem
from app.services.settings_service import SettingsService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last
from tests.fixtures.lesson_fakes import (
    BARS,
    FakeIndicators,
    add_message,
    hline,
    make_session,
    make_user,
    propose,
    service,
    zone,
)

INSTRUCTION = "Move the upper edge to 1060 because the wick top is the real supply"


class Turn:
    """A chat turn in progress: the user's instruction and the empty answer."""

    def __init__(self, db: Session, user_id: int, text: str = INSTRUCTION) -> None:
        self.db = db
        self.user_id = user_id
        self.session = make_session(db, user_id)
        add_message(db, self.session, "assistant", "Proposals.", run_id="run-1")
        self.user = add_message(db, self.session, "user", text)
        self.answer = add_message(db, self.session, "assistant", "", run_id="run-2")
        self.svc = service()
        self.env = ToolEnv(
            db=db,
            user_id=user_id,
            session_id=self.session.id,
            message_id=self.answer.id,
            run_id="run-2",
            symbol="RELIANCE",
            exchange="NSE",
            timeframe="D",
            ohlcv=FakeOhlcv(BARS),
            indicators=FakeIndicators(),
            annotations=self.svc,
            settings=SettingsService(),
            store=ToolResultStore(),
            model_provider="chatgpt_plan",
            model_slug="fake",
            clock=lambda: after_last(BARS),
        )

    def call(self, tool: str, **kwargs: Any) -> dict[str, Any]:
        impl = next(i for i in ALL_TOOLS if i.__name__ == tool)
        body: dict[str, Any] = json.loads(asyncio.run(bind_tool(self.env, impl)(**kwargs)))
        return body

    def revise(self, annotation_id: str, *changes: dict[str, Any]) -> dict[str, Any]:
        return self.call("revise_annotation", annotation_id=annotation_id, changes=list(changes))


@pytest.fixture
def user_id(db: Session) -> int:
    return make_user(db)


def _ist(index: int) -> str:
    return exchanges.ist_date(BARS[index]["time"]).isoformat()


def _event(db: Session) -> AnnotationEvent:
    return db.scalars(select(AnnotationEvent).where(AnnotationEvent.kind == "edited")).one()


# Each change kind.


def test_edge_change_moves_the_upper_edge_of_a_zone(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    upper = max(p["price"] for p in created["points"])
    body = turn.revise(created["id"], {"edge": "upper", "price": upper + 12.3})
    assert body["ok"], body
    data = body["data"]
    assert data["changed"] is True and data["status"] == "edited"
    after = {p["price"] for p in data["after"]}
    assert round(upper + 12.3, 2) in {round(p, 2) for p in after}
    # The lower edge was not touched: its anchor is exactly as stored.
    lower = min(created["points"], key=lambda p: p["price"])
    assert lower in [
        {k: p[k] for k in ("time", "price", "price_source")}
        for p in turn.svc.get(db, user_id, created["id"])["points"]
    ]
    event = _event(db)
    assert event.actor == "human"
    assert event.reason == INSTRUCTION
    assert event.diff["via"] == "chat"
    assert data["instruction"] == INSTRUCTION
    moved = data["moved_points"][0]
    assert event.diff["points"][moved]["delta_price"] == pytest.approx(12.3, abs=0.05)
    assert event.diff["points"][1 - moved]["delta_price"] == 0
    # The moved anchor is now the user's price.
    moved_point = turn.svc.get(db, user_id, created["id"])["points"][moved]
    assert moved_point["price_source"] == "human"


def test_lower_edge_change(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    lower = min(p["price"] for p in created["points"])
    body = turn.revise(created["id"], {"edge": "lower", "price": lower - 5})
    assert body["ok"], body
    prices = sorted(p["price"] for p in turn.svc.get(db, user_id, created["id"])["points"])
    assert prices[0] == pytest.approx(lower - 5, abs=0.05)


def test_point_index_change_moves_time_and_price(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id, "Put the level on the bar of the next swing")
    (created,) = propose(db, user_id, turn.svc, [hline(150)])
    body = turn.revise(
        created["id"], {"point_index": 0, "time": BARS[152]["time"], "price": BARS[152]["low"]}
    )
    assert body["ok"], body
    point = turn.svc.get(db, user_id, created["id"])["points"][0]
    assert point["time"] == BARS[152]["time"]
    assert point["price"] == pytest.approx(BARS[152]["low"], abs=0.05)
    assert _event(db).diff["points"][0]["delta_time_bars"] == 2


def test_start_time_with_an_ist_date_snaps_to_that_days_bar(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id, "Start the zone from that Monday")
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    body = turn.revise(created["id"], {"start_time": _ist(136)})
    assert body["ok"], body
    times = sorted(p["time"] for p in turn.svc.get(db, user_id, created["id"])["points"])
    assert times == [BARS[136]["time"], BARS[150]["time"]]
    diff = _event(db).diff
    assert sorted(p["delta_time_bars"] for p in diff["points"]) == [-4, 0]


def test_end_time_change(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id, "End the zone two bars later")
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    body = turn.revise(created["id"], {"end_time": BARS[152]["time"]})
    assert body["ok"], body
    times = sorted(p["time"] for p in turn.svc.get(db, user_id, created["id"])["points"])
    assert times == [BARS[140]["time"], BARS[152]["time"]]


def test_several_changes_in_one_call(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    upper = max(p["price"] for p in created["points"])
    body = turn.revise(
        created["id"], {"edge": "upper", "price": upper + 5}, {"start_time": _ist(138)}
    )
    assert body["ok"], body
    assert len(db.scalars(select(AnnotationEvent).where(AnnotationEvent.kind == "edited")).all())


def test_a_change_to_the_same_anchors_is_not_an_edit(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [hline(150)])
    body = turn.revise(created["id"], {"point_index": 0, "time": created["points"][0]["time"]})
    assert body["ok"] and body["data"]["changed"] is False
    assert db.scalars(select(AnnotationEvent).where(AnnotationEvent.kind == "edited")).all() == []


# The lesson and the SSE events.


def test_the_revision_is_captured_in_the_turn_lesson_and_announced(
    db: Session, user_id: int
) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    upper = max(p["price"] for p in created["points"])
    body = turn.revise(created["id"], {"edge": "upper", "price": upper + 10})
    lesson = db.scalars(select(Lesson)).one()
    item = db.scalars(select(LessonItem)).one()
    assert item.kind == "chat_revision" and item.message_id == turn.user.id
    assert item.reason == INSTRUCTION
    assert lesson.user_message_ids == [turn.user.id]
    assert "wick top is the real supply" in (lesson.explanation or "")
    assert body["data"]["lesson"] == {
        "lesson_id": lesson.id,
        "title": lesson.title,
        "action": "created",
    }
    events = turn.env.take_events()
    assert ("chart_changed", {"reason": "annotation_revised", "ids": [created["id"]]}) in events
    assert ("lesson", body["data"]["lesson"]) in events


# Validation failures with hints.


def _error(body: dict[str, Any]) -> dict[str, Any]:
    assert body["ok"] is False, body
    error: dict[str, Any] = body["error"]
    return error


def test_edge_on_a_level_is_refused_with_a_hint(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [hline(150)])
    error = _error(turn.revise(created["id"], {"edge": "upper", "price": 1000}))
    assert "zones only" in error["message"]
    assert error["hints"]["use"] == "{point_index: 0, price}"


def test_an_edge_that_crosses_the_other_is_refused(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    lower = min(p["price"] for p in created["points"])
    error = _error(turn.revise(created["id"], {"edge": "upper", "price": lower - 1}))
    assert "cross" in error["message"]
    assert error["hints"]["lower_edge"] == lower


@pytest.mark.parametrize(
    "change",
    [
        {"edge": "upper"},
        {"edge": "upper", "price": 10, "start_time": 1},
        {"point_index": 0},
        {"start_time": "2023-07-03", "price": 10},
        {},
    ],
)
def test_malformed_changes_are_refused(db: Session, user_id: int, change: dict[str, Any]) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    error = _error(turn.revise(created["id"], change))
    assert error["message"]


def test_out_of_range_point_index(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [hline(150)])
    error = _error(turn.revise(created["id"], {"point_index": 3, "price": 1000}))
    assert "between 0 and 0" in error["message"]
    assert error["hints"]["points"]


def test_a_start_after_the_end_is_refused(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    error = _error(turn.revise(created["id"], {"start_time": BARS[155]["time"]}))
    assert "before" in error["message"]
    assert error["hints"]["other_end"]["time"] == BARS[150]["time"]


def test_a_holiday_date_is_refused_with_nearby_trading_days(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    saturday = exchanges.ist_date(BARS[136]["time"])
    while saturday.weekday() != 5:
        saturday -= timedelta(days=1)
    error = _error(turn.revise(created["id"], {"start_time": saturday.isoformat()}))
    assert "no D bar" in error["message"]
    assert error["hints"]["nearby_trading_days"]


def test_an_unreadable_date_is_refused(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone()])
    error = _error(turn.revise(created["id"], {"start_time": "the twelfth"}))
    assert "formats" in error["hints"]


def test_a_time_past_the_last_bar_is_refused_by_the_edit_rules(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    (created,) = propose(db, user_id, turn.svc, [zone(140, 150)])
    error = _error(turn.revise(created["id"], {"end_time": BARS[-1]["time"] + 30 * 86400}))
    assert error["hints"]["requested_points"]


def test_unknown_and_rejected_drawings(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id)
    error = _error(turn.revise("not-an-id", {"edge": "upper", "price": 10}))
    assert "not found" in error["message"]
    (created,) = propose(db, user_id, turn.svc, [zone()])
    turn.svc.reject(db, user_id, created["id"], created["version"])
    error = _error(turn.revise(created["id"], {"edge": "upper", "price": 2000}))
    assert "rejected" in error["message"]
    assert error["hints"]["status"] == "rejected"


def test_another_users_drawing_is_not_found(db: Session, user_id: int) -> None:
    other = make_user(db, "someone-else")
    turn = Turn(db, user_id)
    (created,) = propose(db, other, turn.svc, [zone()])
    error = _error(turn.revise(created["id"], {"edge": "upper", "price": 2000}))
    assert "not found" in error["message"]


# record_lesson_note.


def test_record_lesson_note_tool(db: Session, user_id: int) -> None:
    turn = Turn(db, user_id, "Supply zones start at the last green candle before the drop")
    body = turn.call(
        "record_lesson_note",
        title="Supply zones start at the base",
        text="Draw supply from the last up candle before the impulse down.",
    )
    assert body["ok"], body
    lesson = db.scalars(select(Lesson)).one()
    assert body["data"] == {"lesson_id": lesson.id, "title": lesson.title, "action": "created"}
    item = db.scalars(select(LessonItem)).one()
    assert item.kind == "note" and item.message_id == turn.answer.id
    assert ("lesson", body["data"]) in turn.env.take_events()
    error = _error(turn.call("record_lesson_note", title="", text="x"))
    assert "title" in error["message"]


def test_the_tools_are_on_the_allow_list() -> None:
    from app.agents import safety, tool_kinds

    for tool in corrections.TOOLS:
        assert tool.__name__ in safety.ALLOWED_TOOLS
        assert tool_kinds.kind_of(tool.__name__) == "action"
