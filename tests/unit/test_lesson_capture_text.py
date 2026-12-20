"""Explanation extraction, titles and the explanation and Teach mode turn hooks."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.services.lessons import capture
from app.services.lessons import text as lesson_text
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


# Text helpers.


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Thanks. I moved the zone up because the real base is the last red candle. "
            "Also check the weekly.",
            "Thanks. I moved the zone up because the real base is the last red candle. "
            "Also check the weekly.",
        ),
        ("move the upper edge to 22600", "move the upper edge to 22600"),
        (
            "Zones should start at the base candle, not the breakout.\nThe wick does not count.",
            "Zones should start at the base candle, not the breakout.\nThe wick does not count.",
        ),
        # The sentences that state the correction (its price and date) are kept:
        # a cue-word filter used to keep only "Prefer bodies." here.
        (
            "Wrong. The zone starts at the base candle on 12 Mar, not at the rally candle. "
            "Prefer bodies.",
            "Wrong. The zone starts at the base candle on 12 Mar, not at the rally candle. "
            "Prefer bodies.",
        ),
        (
            "Your level is too high. The real support is the 2 Feb low at 22410. "
            "This matters since we trade it.",
            "Your level is too high. The real support is the 2 Feb low at 22410. "
            "This matters since we trade it.",
        ),
        ("  two   spaces  ", "two spaces"),
        ("   ", ""),
    ],
)
def test_extract_explanation_keeps_the_whole_message(text: str, expected: str) -> None:
    assert lesson_text.extract_explanation(text) == expected


def test_extract_explanation_is_bounded_and_drops_control_characters() -> None:
    text = "because " + "x" * 10_000 + "\x00\x07"
    out = lesson_text.extract_explanation(text, limit=300)
    assert len(out) <= 300 and out.endswith("...")
    assert "\x00" not in out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I moved it, the wick was the real low", True),
        ("It is wrong: the level should be at the close", True),
        ("now show me the weekly chart", False),
        ("thanks!", False),
        # Chart nouns alone are not an explanation: requests and questions.
        ("Now draw the demand zone on the weekly chart", False),
        ("Draw the support level at the swing low", False),
        ("why is support at 1000?", False),
        ("Can you check the resistance zone because it looks wide", False),
        ("The demand zone on the daily", False),
        ("Your level is too high, the real low is the 2 Feb candle", True),
        ("Demand zones always start at the base candle", True),
    ],
)
def test_looks_like_explanation(text: str, expected: bool) -> None:
    assert lesson_text.looks_like_explanation(text) is expected


def test_append_explanation_is_idempotent() -> None:
    once = lesson_text.append_explanation(None, "Because of the wick.", 1000)
    assert lesson_text.append_explanation(once, "Because of the wick.", 1000) == once
    twice = lesson_text.append_explanation(once, "And the close.", 1000)
    assert twice == "Because of the wick.\n\nAnd the close."


def test_titles() -> None:
    assert lesson_text.default_title("edit", "zone", "demand", None) == "Corrected demand zone"
    assert lesson_text.default_title("reject", "hline", "support", "Swing low") == (
        "Rejected Swing low"
    )
    long = "Demand zones start at the last opposite candle before the impulse " * 3
    title = lesson_text.title_from_text(long)
    assert len(title) <= 83 and title.endswith("...")
    assert lesson_text.title_from_text("") == "Taught concept"


# Explanation around a correction.


def _chat_with_proposal(db: Session, user_id: int, **kwargs: Any) -> tuple[Any, Any, Any, Any]:
    session = make_session(db, user_id, **kwargs)
    add_message(db, session, "user", "Find support")
    answer = add_message(db, session, "assistant", "Support at the swing low.", run_id="run-1")
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    return session, answer, svc, created


def _turn(db: Session, session: Any, text: str) -> tuple[Any, Any]:
    user = add_message(db, session, "user", text)
    answer = add_message(db, session, "assistant", "Noted.", run_id=f"run-{user.id[:6]}")
    return user, answer


def test_the_next_message_after_a_drag_becomes_the_explanation(db: Session, user_id: int) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    user, answer = _turn(db, session, "I moved it up because the wick low held twice.")
    results = capture.on_turn_complete(db, answer.id)
    (lesson,) = _lessons(db)
    assert [r.lesson_id for r in results] == [lesson.id]
    assert results[0].event()["action"] == "updated"
    assert lesson.user_message_ids == [user.id]
    assert lesson.explanation == "I moved it up because the wick low held twice."
    # Running the hook again changes nothing.
    capture.on_turn_complete(db, answer.id)
    db.refresh(lesson)
    assert lesson.user_message_ids == [user.id]


def test_an_unrelated_message_is_not_an_explanation(db: Session, user_id: int) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    _, answer = _turn(db, session, "now show me the weekly chart")
    assert capture.on_turn_complete(db, answer.id) == []
    (lesson,) = _lessons(db)
    assert lesson.user_message_ids == [] and lesson.explanation is None


def test_a_message_outside_the_window_is_not_an_explanation(db: Session, user_id: int) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    window = load_capture_settings(db).explanation_window_seconds
    for item in _items(db, lesson):
        age(item, db, window + 60, "created_at")
    _, answer = _turn(db, session, "I moved it because the wick held.")
    assert capture.on_turn_complete(db, answer.id) == []


def test_a_message_just_before_the_drag_explains_it(db: Session, user_id: int) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    before = add_message(db, session, "user", "That support is too low, the wick held higher.")
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    assert lesson.user_message_ids == [before.id]
    assert "wick held higher" in (lesson.explanation or "")


def test_the_question_before_the_proposal_is_not_an_explanation(db: Session, user_id: int) -> None:
    session = make_session(db, user_id)
    add_message(db, session, "user", "Where is the support level on this chart?")
    add_message(db, session, "assistant", "Here.", run_id="run-1")
    svc = service()
    (created,) = propose(db, user_id, svc, [hline()])
    drag_price(db, user_id, svc, created, 10.0)
    (lesson,) = _lessons(db)
    assert lesson.user_message_ids == []


def test_images_of_the_explaining_turn_are_linked_with_the_agent_reading(
    db: Session, user_id: int
) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    user, answer = _turn(db, session, "See my chart: the level is at the wick.")
    image = add_attachment(db, user_id, user, caption="Corrected level")
    capture.on_turn_complete(db, answer.id)
    (lesson,) = _lessons(db)
    (link,) = db.scalars(select(LessonAttachment)).all()
    assert link.lesson_id == lesson.id and link.attachment_id == image.id
    assert link.caption == "Corrected level" and link.agent_reading_id is None
    assert [i.kind for i in _items(db, lesson)] == ["edit", "image"]
    # The agent records its reading later in the turn: the next hook run links it.
    reading = add_reading(db, image, answer)
    capture.on_turn_complete(db, answer.id)
    db.refresh(link)
    assert link.agent_reading_id == reading.id
    assert [i.kind for i in _items(db, lesson)] == ["edit", "image"]


def test_images_alone_explain_a_correction(db: Session, user_id: int) -> None:
    session, _, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    user, answer = _turn(db, session, "here")
    add_attachment(db, user_id, user)
    assert len(capture.on_turn_complete(db, answer.id)) == 1


def test_lessons_for_messages_maps_answers_and_user_messages(db: Session, user_id: int) -> None:
    from app.services.lessons.service import lessons_for_messages

    session, agent_answer, svc, created = _chat_with_proposal(db, user_id)
    drag_price(db, user_id, svc, created, 10.0)
    user, answer = _turn(db, session, "I moved it because the wick held.")
    capture.on_turn_complete(db, answer.id)
    (lesson,) = _lessons(db)
    found = lessons_for_messages(db, user_id, [agent_answer.id, user.id, answer.id])
    entry = {"lesson_id": lesson.id, "title": lesson.title}
    assert found[agent_answer.id] == [entry] and found[user.id] == [entry]
    assert answer.id not in found


# Teach mode.


def test_teach_notes_group_by_title_within_the_chat(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    user, answer = _turn(db, session, "A demand zone starts at the base candle because...")
    first = capture.record_note(
        db,
        user_id=user_id,
        assistant_message_id=answer.id,
        title="Demand zones start at the base",
        text="The zone starts at the last opposite candle before the impulse.",
    )
    assert first.created is True
    user2, answer2 = _turn(db, session, "And the zone ends at the impulse start.")
    second = capture.record_note(
        db,
        user_id=user_id,
        assistant_message_id=answer2.id,
        title="demand zones start at the base",
        text="The top is the body high of the base candle.",
    )
    assert second.created is False and second.lesson_id == first.lesson_id
    third = capture.record_note(
        db,
        user_id=user_id,
        assistant_message_id=answer2.id,
        title="Trend lines touch wicks",
        text="Trend lines are drawn through wicks, not closes.",
    )
    assert third.created is True
    lessons = _lessons(db)
    assert len(lessons) == 2
    concept = next(lesson for lesson in lessons if lesson.id == first.lesson_id)
    assert concept.teach is True and concept.session_id == session.id
    assert concept.user_message_ids == [user.id, user2.id]
    assert [i.kind for i in _items(db, concept)] == ["note", "note"]
    assert _items(db, concept)[0].after["title"] == "Demand zones start at the base"


def test_record_note_needs_a_title_and_text(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    _, answer = _turn(db, session, "hello")
    with pytest.raises(ValueError):
        capture.record_note(
            db, user_id=user_id, assistant_message_id=answer.id, title=" ", text="x"
        )
    with pytest.raises(LookupError):
        capture.record_note(
            db, user_id=user_id + 1, assistant_message_id=answer.id, title="T", text="x"
        )


def test_teach_mode_captures_a_message_the_agent_did_not_note(db: Session, user_id: int) -> None:
    session = make_session(db, user_id, teach=True)
    user, answer = _turn(db, session, "Liquidity sits above equal highs. Stops cluster there.")
    (result,) = capture.on_turn_complete(db, answer.id)
    assert result.created is True and result.title == "Liquidity sits above equal highs"
    (lesson,) = _lessons(db)
    assert lesson.teach is True and lesson.user_message_ids == [user.id]
    # The next message in the teach window extends the same concept.
    user2, answer2 = _turn(db, session, "Price often sweeps them before reversing.")
    (again,) = capture.on_turn_complete(db, answer2.id)
    assert again.created is False and again.lesson_id == lesson.id
    db.refresh(lesson)
    assert lesson.user_message_ids == [user.id, user2.id]


def test_outside_teach_mode_a_plain_message_is_not_a_lesson(db: Session, user_id: int) -> None:
    session = make_session(db, user_id)
    _, answer = _turn(db, session, "Liquidity sits above equal highs.")
    assert capture.on_turn_complete(db, answer.id) == []
    assert _lessons(db) == []
