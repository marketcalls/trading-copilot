"""Lesson capture: events from accept, reject, edit and chat revision, grouping, idempotency."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AnnotationEvent
from app.db.models.lesson import Lesson, LessonItem
from app.services.chart.annotation_service import ChatInstruction
from app.services.lessons import capture
from app.services.lessons.settings import load_capture_settings, save_capture_settings
from tests.fixtures.lesson_fakes import (
    ATR,
    add_message,
    age,
    drag_price,
    hline,
    make_session,
    make_user,
    propose,
    run,
    service,
    zone,
)


@pytest.fixture
def user_id(db: Session) -> int:
    return make_user(db)


def _lessons(db: Session) -> list[Lesson]:
    return list(db.scalars(select(Lesson).order_by(Lesson.created_at)))


def _items(db: Session, lesson: Lesson) -> list[LessonItem]:
    return list(
        db.scalars(
            select(LessonItem).where(LessonItem.lesson_id == lesson.id).order_by(LessonItem.id)
        )
    )


def _agent_chat(db: Session, user_id: int, **kwargs: Any) -> tuple[Any, Any, Any]:
    session = make_session(db, user_id, **kwargs)
    question = add_message(db, session, "user", "Where is support on RELIANCE?")
    answer = add_message(
        db, session, "assistant", "Support is at the swing low.", run_id="run-1",
        chart_state_version=3,
    )  # fmt: skip
    return session, question, answer


# Events from each review action.


def test_a_drag_edit_creates_a_lesson_with_context_and_the_event_diff(
    db: Session, user_id: int
) -> None:
    session, _, answer = _agent_chat(db, user_id)
    svc = service()
    (created,) = propose(db, user_id, svc, [hline(label="Swing low support")])
    edited = drag_price(db, user_id, svc, created, 10.0)

    (lesson,) = _lessons(db)
    assert lesson.user_id == user_id and lesson.status == "open"
    assert (lesson.symbol, lesson.exchange, lesson.timeframe) == ("RELIANCE", "NSE", "D")
    assert lesson.session_id == session.id
    assert lesson.agent_message_id == answer.id
    assert lesson.title == "Corrected Swing low support"
    assert lesson.chart_state is not None
    assert lesson.chart_state["agent_saw_version"] == 3
    assert lesson.chart_state_version == lesson.chart_state["version"]
    assert [a["id"] for a in lesson.chart_state["annotations"]] == [created["id"]]
    (item,) = _items(db, lesson)
    event = db.scalars(
        select(AnnotationEvent).where(AnnotationEvent.kind == "edited")
    ).one()
    assert item.kind == "edit" and item.event_id == event.id
    assert item.annotation_id == created["id"]
    # The geometry is copied from the event, so it survives a later delete.
    assert item.before == event.before and item.after == event.after
    assert item.diff == event.diff
    point = item.diff["points"][0]
    assert point["delta_price"] == pytest.approx(10.0, abs=0.05)
    assert point["delta_atr"] == pytest.approx(point["delta_price"] / ATR)
    assert svc.last_lesson is not None and svc.last_lesson.lesson_id == lesson.id
    assert svc.last_lesson.created is True
    assert edited["status"] == "edited"


def test_accept_and_reject_of_one_answer_group_into_one_lesson(
    db: Session, user_id: int
) -> None:
    _agent_chat(db, user_id)
    svc = service()
    first, second, third = propose(
        db, user_id, svc, [hline(150), hline(120, semantic="resistance"), zone()]
    )
    svc.accept(db, user_id, first["id"], first["version"])
    svc.reject(db, user_id, second["id"], second["version"], "The level never held a close")
    drag_price(db, user_id, svc, third, 5.0)

    (lesson,) = _lessons(db)
    assert [i.kind for i in _items(db, lesson)] == ["accept", "reject", "edit"]
    reject = _items(db, lesson)[1]
    assert reject.reason == "The level never held a close"
    assert lesson.explanation == "The level never held a close"
    assert lesson.title.startswith("Accepted")


def test_edits_of_one_annotation_outside_the_window_start_a_new_lesson(
    db: Session, user_id: int
) -> None:
    _agent_chat(db, user_id)
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    first = drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    window = load_capture_settings(db).window_seconds
    age(lesson, db, window + 60)
    drag_price(db, user_id, svc, first, 5.0)
    lessons = _lessons(db)
    assert len(lessons) == 2
    assert [i.kind for i in _items(db, lessons[1])] == ["edit"]


def test_edits_of_one_annotation_inside_the_window_extend_the_lesson(
    db: Session, user_id: int
) -> None:
    svc = service()
    # No chat at all (demo proposals have no run id): grouping is by annotation.
    (created,) = propose(db, user_id, svc, [hline()], run_id=None)
    first = drag_price(db, user_id, svc, created, 10.0)
    drag_price(db, user_id, svc, first, 5.0)
    (lesson,) = _lessons(db)
    assert [i.kind for i in _items(db, lesson)] == ["edit", "edit"]
    assert lesson.agent_message_id is None and lesson.session_id is None


def test_grouping_by_agent_message_can_be_turned_off(db: Session, user_id: int) -> None:
    _agent_chat(db, user_id)
    save_capture_settings(db, {"group_by_agent_message": False})
    svc = service()
    first, second = propose(db, user_id, svc, [hline(150), hline(120)])
    svc.accept(db, user_id, first["id"], first["version"])
    svc.accept(db, user_id, second["id"], second["version"])
    assert len(_lessons(db)) == 2


def test_accepts_are_not_captured_when_turned_off(db: Session, user_id: int) -> None:
    save_capture_settings(db, {"capture_accepts": False})
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    svc.accept(db, user_id, created["id"], created["version"])
    assert _lessons(db) == []
    assert svc.last_lesson is None


def test_a_reviewed_lesson_is_never_extended(db: Session, user_id: int) -> None:
    _agent_chat(db, user_id)
    svc = service()
    first, second = propose(db, user_id, svc, [hline(150), hline(120)])
    svc.accept(db, user_id, first["id"], first["version"])
    (lesson,) = _lessons(db)
    lesson.status = "reviewed"
    db.commit()
    svc.accept(db, user_id, second["id"], second["version"])
    assert len(_lessons(db)) == 2


def test_human_drawings_are_not_lessons(db: Session, user_id: int) -> None:
    svc = service()
    result = run(svc.propose(db, user_id, "RELIANCE", "NSE", "D", [hline()], author="human"))
    created = result["created"][0]
    svc.reject(db, user_id, created["id"], created["version"])
    assert _lessons(db) == []


def test_capture_is_idempotent_per_event(db: Session, user_id: int) -> None:
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    accepted = svc.accept(db, user_id, created["id"], created["version"])
    from app.db.models import Annotation

    row = db.get(Annotation, accepted["id"])
    event = db.scalars(select(AnnotationEvent).where(AnnotationEvent.kind == "accepted")).one()
    again = capture.on_annotation_event(db, row, event)
    assert again is not None and again.created is False
    (lesson,) = _lessons(db)
    assert len(_items(db, lesson)) == 1


def test_a_capture_failure_never_fails_the_review(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("capture is broken")

    monkeypatch.setattr(capture, "on_annotation_event", boom)
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    accepted = svc.accept(db, user_id, created["id"], created["version"])
    assert accepted["status"] == "accepted"
    assert svc.get(db, user_id, created["id"])["status"] == "accepted"
    assert "Lesson capture failed" in caplog.text
    assert _lessons(db) == []


def test_deleting_the_annotation_keeps_the_lesson_geometry(db: Session, user_id: int) -> None:
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    edited = drag_price(db, user_id, svc, created, 10.0)
    svc.delete(db, user_id, edited["id"], edited["version"])
    (lesson,) = _lessons(db)
    (item,) = _items(db, lesson)
    assert item.diff["points"][0]["delta_price"] == pytest.approx(10.0, abs=0.05)


# Chat revisions.


def test_a_chat_revision_is_captured_with_the_instruction_and_its_turn(
    db: Session, user_id: int
) -> None:
    session, _, _ = _agent_chat(db, user_id)
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    instruction = add_message(
        db, session, "user", "Move it up by ten because the wick rejected there"
    )
    add_message(db, session, "assistant", "", run_id="run-2")
    points = [{"time": created["points"][0]["time"], "price": created["points"][0]["price"] + 10}]
    run(
        svc.edit(
            db,
            user_id,
            created["id"],
            created["version"],
            points,
            instruction=ChatInstruction(text=instruction.content, message_id=instruction.id),
        )
    )
    event = db.scalars(select(AnnotationEvent).where(AnnotationEvent.kind == "edited")).one()
    assert event.actor == "human"
    assert event.reason == instruction.content
    assert event.diff["via"] == "chat"
    (lesson,) = _lessons(db)
    (item,) = _items(db, lesson)
    assert item.kind == "chat_revision"
    assert item.message_id == instruction.id
    assert item.reason == instruction.content
    assert lesson.user_message_ids == [instruction.id]
    assert lesson.explanation == "Move it up by ten because the wick rejected there"


def test_corrections_of_one_turn_share_the_turn_lesson(db: Session, user_id: int) -> None:
    session = make_session(db, user_id)
    svc = service()
    # Two drawings from two different answers, revised in one later turn.
    add_message(db, session, "assistant", "a", run_id="run-1")
    (first,) = propose(db, user_id, svc, [hline(150)], run_id="run-1")
    add_message(db, session, "assistant", "b", run_id="run-9")
    (second,) = propose(db, user_id, svc, [hline(120)], run_id="run-9")
    turn = add_message(db, session, "user", "Move both levels up by 5")
    for created in (first, second):
        price = created["points"][0]["price"] + 5
        run(
            svc.edit(
                db,
                user_id,
                created["id"],
                created["version"],
                [{"time": created["points"][0]["time"], "price": price}],
                instruction=ChatInstruction(text=turn.content, message_id=turn.id),
            )
        )
    (lesson,) = _lessons(db)
    assert [i.kind for i in _items(db, lesson)] == ["chat_revision", "chat_revision"]
    assert lesson.user_message_ids == [turn.id]
