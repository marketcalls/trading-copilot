"""Review fixes of lesson capture: notes join the correction they explain, image
corrections are linked deterministically, Teach mode keeps one lesson per
concept, requests are not explanations, the chart snapshot is replayable,
grouping ignores user edits, readings refresh and renamed concepts are found."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Annotation
from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.services.lessons import capture
from app.services.lessons import service as lesson_service
from app.services.lessons.settings import load_capture_settings
from tests.fixtures.lesson_fakes import (
    add_attachment,
    add_message,
    add_reading,
    age,
    drag_price,
    hline,
    make_session,
    make_user,
    propose,
    service,
    zone,
)


@pytest.fixture
def user_id(db: Session) -> int:
    return make_user(db)


def _lessons(db: Session) -> list[Lesson]:
    return list(db.scalars(select(Lesson).order_by(Lesson.created_at, Lesson.id)))


def _kinds(db: Session, lesson: Lesson) -> list[str]:
    return [
        i.kind
        for i in db.scalars(
            select(LessonItem).where(LessonItem.lesson_id == lesson.id).order_by(LessonItem.id)
        )
    ]


def _proposal(db: Session, user_id: int, items: list[dict[str, Any]], **kw: Any) -> Any:
    session = make_session(db, user_id, **kw)
    add_message(db, session, "user", "Find the demand zone")
    answer = add_message(db, session, "assistant", "Here it is.", run_id="run-1")
    svc = service()
    created = propose(db, user_id, svc, items)
    return session, answer, svc, created


def _note(db: Session, user_id: int, answer: Any, title: str, text: str, **kw: Any) -> Any:
    return capture.record_note(
        db, user_id=user_id, assistant_message_id=answer.id, title=title, text=text, **kw
    )


# 7. A note explaining a drag joins the drag's lesson.


def test_drag_then_explanation_then_note_is_one_lesson(db: Session, user_id: int) -> None:
    session, _, svc, (created,) = _proposal(db, user_id, [zone()])
    drag_price(db, user_id, svc, created, 10.0)
    text = "I moved it because demand zones start at the base candle"
    add_message(db, session, "user", text)
    answer = add_message(db, session, "assistant", "Got it.", run_id="run-2")
    _note(db, user_id, answer, "Demand zones start at the base candle", "From the base candle.")
    capture.on_turn_complete(db, answer.id)
    (lesson,) = _lessons(db)
    assert _kinds(db, lesson) == ["edit", "note"]
    assert lesson.explanation == text


def test_a_note_naming_the_annotation_joins_its_lesson(db: Session, user_id: int) -> None:
    session, _, svc, (created,) = _proposal(db, user_id, [zone()])
    drag_price(db, user_id, svc, created, 10.0)
    add_message(db, session, "user", "ok")
    answer = add_message(db, session, "assistant", "Noted.", run_id="run-2")
    _note(db, user_id, answer, "Zone edges", "Use the wick.", annotation_id=created["id"])
    (lesson,) = _lessons(db)
    assert _kinds(db, lesson) == ["edit", "note"]


# 8. Image corrections reach the lesson without record_lesson_note.


def test_reviewing_an_image_proposal_links_the_image_and_its_reading(
    db: Session, user_id: int
) -> None:
    session = make_session(db, user_id)
    marked = add_message(db, session, "user", "This is how I mark the demand zone")
    image = add_attachment(db, user_id, marked, caption="My demand zone")
    answer = add_message(db, session, "assistant", "Mapped it.", run_id="run-1")
    reading = add_reading(db, image, answer)
    svc = service()
    item = hline()
    item["points"][0]["price_source"] = "estimated_image"
    (created,) = propose(db, user_id, svc, [item])
    assert capture.on_turn_complete(db, answer.id) == []
    svc.accept(db, user_id, created["id"], created["version"])
    (lesson,) = _lessons(db)
    assert lesson.user_message_ids == [marked.id]
    link = db.scalars(select(LessonAttachment)).one()
    assert link.attachment_id == image.id
    assert link.caption == "My demand zone"
    assert link.agent_reading_id == reading.id
    assert "image" in _kinds(db, lesson)


# 9. Teach mode: one lesson per concept.


def _teach_turn(db: Session, session: Any, text: str, run_id: str) -> tuple[Any, Any]:
    user = add_message(db, session, "user", text)
    answer = add_message(db, session, "assistant", "Tell me more?", run_id=run_id)
    return user, answer


def test_teach_mode_keeps_one_lesson_per_concept(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(
        db, session, "Let me teach you demand zones. They start at the base candle.", "t1"
    )
    capture.on_turn_complete(db, a1.id)
    (placeholder,) = _lessons(db)
    _, a2 = _teach_turn(db, session, "The base is the last red candle before the rally.", "t2")
    result = _note(db, user_id, a2, "Demand zones start at the base candle", "From the base.")
    capture.on_turn_complete(db, a2.id)
    (concept,) = _lessons(db)
    assert concept.id == placeholder.id == result.lesson_id
    assert concept.title == "Demand zones start at the base candle"
    _, a3 = _teach_turn(db, session, "Next: supply zones are the mirror image.", "t3")
    capture.on_turn_complete(db, a3.id)
    first, second = _lessons(db)
    assert first.id == concept.id
    assert "supply zones" not in (first.explanation or "")
    assert "supply zones" in (second.explanation or "")


def test_a_note_for_an_earlier_concept_absorbs_the_placeholder(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(db, session, "Demand zones start at the base candle.", "t1")
    first = _note(db, user_id, a1, "Demand zones", "Base candle.")
    _, a2 = _teach_turn(db, session, "Also, the zone ends at the rally candle.", "t2")
    capture.on_turn_complete(db, a2.id)
    assert len(_lessons(db)) == 2  # a placeholder for the unclassified turn
    _, a3 = _teach_turn(db, session, "And wicks count for the edges.", "t3")
    _note(db, user_id, a3, "Demand zones", "Wicks count.", lesson_id=first.lesson_id)
    (lesson,) = _lessons(db)
    assert lesson.id == first.lesson_id
    assert "rally candle" in (lesson.explanation or "")
    assert "wicks count" in (lesson.explanation or "").lower()


# 11. Requests and questions are not explanations.


def test_a_request_after_a_drag_is_not_its_explanation(db: Session, user_id: int) -> None:
    session, _, svc, (created,) = _proposal(db, user_id, [hline()])
    drag_price(db, user_id, svc, created, 10.0)
    add_message(db, session, "user", "Now draw the demand zone on the weekly chart")
    answer = add_message(db, session, "assistant", "Drawing.", run_id="run-2")
    assert capture.on_turn_complete(db, answer.id) == []
    (lesson,) = _lessons(db)
    assert lesson.explanation is None


def test_a_question_before_a_drag_is_not_its_explanation(db: Session, user_id: int) -> None:
    session, _, svc, (created,) = _proposal(db, user_id, [hline()])
    add_message(db, session, "user", "why is support at 1000?")
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    assert lesson.user_message_ids == [] and lesson.explanation is None


# 13. The snapshot shows the agent's view and survives a busy chart.


def test_snapshot_keeps_the_reviewed_drawing_as_proposed(db: Session, user_id: int) -> None:
    session, _, svc, (created,) = _proposal(db, user_id, [hline()])
    old = propose(db, user_id, svc, [hline(100 + i % 40) for i in range(20)])
    for row in db.scalars(select(Annotation).where(Annotation.id.in_([o["id"] for o in old]))):
        row.created_at = row.created_at.replace(year=2020)
    db.commit()
    original = created["points"][0]["price"]
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    snap = lesson.chart_state
    assert snap["schema"] == 2
    assert snap["as_of"] and "indicators" in snap
    entry = next(e for e in snap["annotations"] if e["id"] == created["id"])
    assert entry["as_reviewed"] is True
    assert entry["points"][0]["price"] == original  # what the agent proposed


def test_snapshot_always_contains_the_focus_on_a_crowded_chart(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capture, "MAX_SNAPSHOT_ANNOTATIONS", 5)
    session, _, svc, (created,) = _proposal(db, user_id, [hline()])
    propose(db, user_id, svc, [hline(100 + i) for i in range(12)])
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    ids = [e["id"] for e in lesson.chart_state["annotations"]]
    assert created["id"] in ids
    assert len(ids) <= 6


# 15. A user edit does not reopen the grouping window.


def test_editing_an_old_lesson_does_not_pull_new_captures_into_it(
    db: Session, user_id: int
) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(db, session, "Balance zones have flat edges.", "t1")
    capture.on_turn_complete(db, a1.id)
    (old,) = _lessons(db)
    window = load_capture_settings(db).teach_window_seconds
    message = db.get(type(a1), old.user_message_ids[0])
    age(old, db, window + 600, "created_at", "updated_at")
    age(message, db, window + 600, "created_at")
    lesson_service.update_lesson(db, user_id, old.id, {"important": True})
    _, a2 = _teach_turn(db, session, "Trend lines join two swing lows.", "t2")
    capture.on_turn_complete(db, a2.id)
    lessons = _lessons(db)
    assert len(lessons) == 2
    db.refresh(old)
    assert "Trend lines" not in (old.explanation or "")


# 16. A new reading reaches lessons the current turn did not touch.


def test_a_later_reading_refreshes_the_lesson_of_an_earlier_image(
    db: Session, user_id: int
) -> None:
    session = make_session(db, user_id)
    marked = add_message(db, session, "user", "My zone")
    image = add_attachment(db, user_id, marked)
    answer = add_message(db, session, "assistant", "Proposed.", run_id="run-1")
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    drag_price(db, user_id, svc, created, 10.0)
    link = db.scalars(select(LessonAttachment)).one()
    assert link.agent_reading_id is None
    later = add_message(db, session, "assistant", "Read it again.", run_id="run-9")
    reading = add_reading(db, image, later)
    results = capture.refresh_readings_for_attachment(db, user_id, image.id)
    db.refresh(link)
    assert link.agent_reading_id == reading.id
    assert [r.lesson_id for r in results] == [link.lesson_id]
    assert answer is not None


# 19. A renamed concept is still found (by id, or by the title it was noted under).


def test_a_renamed_concept_is_found_by_its_noted_title(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(db, session, "Balance zone edges are the wicks.", "t1")
    first = _note(db, user_id, a1, "Balance zone edges", "Wicks.")
    lesson_service.update_lesson(db, user_id, first.lesson_id, {"title": "My balance rule"})
    _, a2 = _teach_turn(db, session, "And they need three touches.", "t2")
    again = _note(db, user_id, a2, "Balance zone edges", "Three touches.")
    assert again.lesson_id == first.lesson_id
    (lesson,) = _lessons(db)
    assert lesson.title == "My balance rule"
    assert _kinds(db, lesson).count("note") == 2


def test_a_lesson_id_must_be_an_open_lesson_of_the_user(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(db, session, "Something.", "t1")
    with pytest.raises(LookupError):
        _note(db, user_id, a1, "X", "Y", lesson_id="not-a-lesson")


def test_teach_context_lists_the_chats_lessons(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, a1 = _teach_turn(db, session, "Something.", "t1")
    result = _note(db, user_id, a1, "Concept one", "Text.")
    text = capture.chat_lessons_context(db, user_id, session.id)
    assert "## Lessons in this chat" in text
    assert result.lesson_id in text and "Concept one" in text
