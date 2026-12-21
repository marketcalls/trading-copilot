"""Acceptance fixes of lesson filing (record_lesson_note).

D1: an untargeted note is a new concept unless the turn's message explains
the latest correction and that correction needs a reason (an accept does
not). D2: a lesson the agent names by id that still has its automatic
correction title takes the note's title, is marked as taught in Teach mode,
and one user message is never linked to two lessons in the same turn.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.lesson import Lesson, LessonItem
from app.services.lessons import capture
from tests.fixtures.lesson_fakes import (
    add_message,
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


def _note(db: Session, user_id: int, answer: Any, title: str, text: str, **kw: Any) -> Any:
    return capture.record_note(
        db, user_id=user_id, assistant_message_id=answer.id, title=title, text=text, **kw
    )


def _chat_with_proposal(db: Session, user_id: int, items: list[dict[str, Any]], **kw: Any) -> Any:
    session = make_session(db, user_id, **kw)
    add_message(db, session, "user", "Find the demand zone")
    add_message(db, session, "assistant", "Here it is.", run_id="run-1")
    svc = service()
    return session, svc, propose(db, user_id, svc, items)


def test_a_preference_after_an_accept_gets_its_own_lesson(db: Session, user_id: int) -> None:
    """The acceptance run: P1 landed in the image lesson because of an accept."""
    session, svc, (created,) = _chat_with_proposal(db, user_id, [zone()])
    svc.accept(db, user_id, created["id"], created["version"])
    (accepted,) = _lessons(db)
    text = "Preference: on the daily chart, always show the 20 and 50 EMAs."
    add_message(db, session, "user", text)
    answer = add_message(db, session, "assistant", "Noted.", run_id="run-2")
    result = _note(db, user_id, answer, "Daily trend context: 20 and 50 EMAs", "EMA 20 and 50.")
    capture.on_turn_complete(db, answer.id)
    assert result.created is True
    assert result.lesson_id != accepted.id
    db.refresh(accepted)
    assert _kinds(db, accepted) == ["accept"]
    assert "EMA" not in (accepted.explanation or "")
    preference = db.get(Lesson, result.lesson_id)
    assert preference is not None
    assert preference.title == "Daily trend context: 20 and 50 EMAs"
    assert preference.explanation == text


def test_a_note_after_a_plain_message_does_not_join_a_reject(db: Session, user_id: int) -> None:
    session, svc, (created,) = _chat_with_proposal(db, user_id, [hline()])
    svc.reject(db, user_id, created["id"], created["version"])
    add_message(db, session, "user", "Keep answers short, facts first")
    answer = add_message(db, session, "assistant", "Noted.", run_id="run-2")
    result = _note(db, user_id, answer, "Short answers", "Facts first, then levels.")
    assert result.created is True
    rejected = _lessons(db)[0]
    assert _kinds(db, rejected) == ["reject"]


def test_an_explanation_after_a_reject_still_joins_it(db: Session, user_id: int) -> None:
    session, svc, (created,) = _chat_with_proposal(db, user_id, [hline()])
    svc.reject(db, user_id, created["id"], created["version"])
    add_message(db, session, "user", "Wrong level, support must sit on a weekly close")
    answer = add_message(db, session, "assistant", "Understood.", run_id="run-2")
    result = _note(db, user_id, answer, "Support on closes", "Use weekly closes.")
    (lesson,) = _lessons(db)
    assert result.lesson_id == lesson.id
    assert _kinds(db, lesson) == ["reject", "note"]


def test_a_new_title_does_not_join_a_correction_that_already_has_a_note(
    db: Session, user_id: int
) -> None:
    session, svc, (created,) = _chat_with_proposal(db, user_id, [zone()])
    moved = drag_price(db, user_id, svc, created, 10.0)
    add_message(db, session, "user", "I moved it because zones start at the base candle")
    a2 = add_message(db, session, "assistant", "Got it.", run_id="run-2")
    first = _note(db, user_id, a2, "Zones start at the base candle", "Base candle.")
    # A second drag of the same drawing extends that lesson, which now has a note.
    drag_price(db, user_id, svc, moved, 5.0)
    assert len(_lessons(db)) == 1
    add_message(db, session, "user", "I always prefer the daily EMAs shown")
    a3 = add_message(db, session, "assistant", "Noted.", run_id="run-3")
    second = _note(db, user_id, a3, "Daily EMAs", "Show EMA 20 and 50 on daily.")
    assert second.lesson_id != first.lesson_id
    assert second.created is True


def test_a_teach_note_naming_an_auto_titled_correction_retitles_it(
    db: Session, user_id: int
) -> None:
    """The acceptance run: lesson 7c8b2c5f kept 'Rejected Early 2022 balance' and teach=0."""
    session, svc, (created,) = _chat_with_proposal(db, user_id, [zone()])
    svc.reject(db, user_id, created["id"], created["version"], "too few touches")
    (correction,) = _lessons(db)
    assert correction.title == "Rejected Demand zone"
    assert correction.teach is False
    # The user turns Teach mode on after reviewing (as in the acceptance run).
    session.teach_mode = True
    db.commit()
    add_message(
        db, session, "user", "Rule 1: three weekly closes per edge. Rule 2: edges on closes."
    )
    answer = add_message(db, session, "assistant", "Noted both.", run_id="run-2")
    first = _note(
        db,
        user_id,
        answer,
        "Three weekly close touches per edge",
        "3 per edge.",
        lesson_id=correction.id,
    )
    second = _note(db, user_id, answer, "Edges on weekly closes", "Highest and lowest close.")
    db.refresh(correction)
    assert first.lesson_id == correction.id
    assert correction.title == "Three weekly close touches per edge"
    assert correction.teach is True
    assert second.lesson_id != correction.id
    # One user message, one lesson: the second concept does not link it again.
    linked = [lesson for lesson in _lessons(db) if lesson.user_message_ids]
    assert [lesson.id for lesson in linked] == [correction.id]


def test_a_title_the_user_typed_is_kept_when_a_note_names_the_lesson(
    db: Session, user_id: int
) -> None:
    session, svc, (created,) = _chat_with_proposal(db, user_id, [zone()])
    svc.reject(db, user_id, created["id"], created["version"])
    (correction,) = _lessons(db)
    correction.title = "My own title"
    db.commit()
    add_message(db, session, "user", "Because zones need three touches")
    answer = add_message(db, session, "assistant", "Noted.", run_id="run-2")
    _note(db, user_id, answer, "Three touches", "3 per edge.", lesson_id=correction.id)
    db.refresh(correction)
    assert correction.title == "My own title"
    assert correction.teach is False
