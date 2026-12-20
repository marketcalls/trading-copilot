"""Image attachments in chat turns: sent to a vision model, never dropped for a blind one.

The scripted Responses fake records every request body, so the tests can
see exactly which images reached the model (``input_image`` parts) and
that they are the stripped LLM copies, not the uploaded originals.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.agents import sse
from app.db.models import Attachment, ChatMessage, ImageReading
from app.db.repositories import llm_models as models_repo
from app.services.llm.base import PROVIDER_PLAN
from tests.fakes.fake_responses import input_images, text, tool_call
from tests.fixtures import image_files as files
from tests.integration.test_chat_api import SERIES, Wired
from tests.integration.test_chat_api import wired as wired


def _upload(w: Wired, *items: bytes, caption: str | None = None) -> list[dict[str, Any]]:
    response = w.client.post(
        "/api/attachments",
        files=[("files", (f"img{i}.png", data, "image/png")) for i, data in enumerate(items)],
        data={"caption": caption} if caption else {},
        headers={"X-CSRF-Token": w.logged.csrf},
    )
    assert response.status_code == 201, response.text
    return list(response.json()["attachments"])


def _vision_on(w: Wired, slug: str | None = None) -> None:
    with w.db() as db:
        for row in models_repo.list_for(db, PROVIDER_PLAN):
            if slug is None or row.slug == slug:
                row.vision_probe = "passed"
                row.supports_tools = True
        db.commit()


def _names(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [name for name, _ in events]


def _event(events: list[tuple[str, dict[str, Any]]], name: str) -> dict[str, Any]:
    return next(data for n, data in events if n == name)


def _user_message(w: Wired, session_id: str) -> ChatMessage:
    with w.db() as db:
        return db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id, ChatMessage.role == "user")
            .order_by(ChatMessage.seq.desc())
        ).first()


def test_vision_model_gets_the_llm_copies_as_input_images(wired: Wired) -> None:
    _vision_on(wired)
    items = _upload(wired, files.jpeg(exif=True), files.png(), caption="my zone")
    ids = [i["id"] for i in items]
    wired.fake.queue(text("I see two images."))
    session_id = wired.new_session()
    events = wired.turn(
        session_id, {"text": "here is my correction", "chart": SERIES, "attachment_ids": ids}
    )
    names = _names(events)
    assert names[0] == "start" and names[-1] == "done"
    assert events[0][1]["model"]["vision"] is True
    assert _event(events, sse.ATTACHMENTS) == {"ids": ids, "sent_to_model": True}
    assert "warning" not in names

    sent = input_images(wired.fake.bodies()[-1])
    llm_copies = [wired.client.get(i["llm_url"]).content for i in items]
    assert sent == llm_copies
    # The model got the stripped copy, never the original with its EXIF.
    assert files.jpeg(exif=True) not in sent
    assert all(b"TestCam" not in image for image in sent)

    user = _user_message(wired, session_id)
    with wired.db() as db:
        rows = [db.get(Attachment, i) for i in ids]
        assert all(r is not None and r.message_id == user.id for r in rows)
        assert all(r is not None and r.sent_at is not None for r in rows)
        answer = db.get(ChatMessage, events[0][1]["message_id"])
        assert answer is not None
        assert answer.image_attached is True
        assert answer.context_trace["attachments"] == {"ids": ids, "sent_to_model": True}
        assert answer.model_slug  # which model produced it
    assert user.image_attached is True

    # The model's context lists the images by id with the caption.
    instructions = str(wired.fake.bodies()[-1].get("instructions"))
    assert ids[0] in instructions and "my zone" in instructions

    # History shows the images on the user message, by authenticated URL.
    detail = wired.client.get(f"/api/chat/sessions/{session_id}").json()
    user_entry = next(m for m in detail["messages"] if m["role"] == "user")
    assert [a["id"] for a in user_entry["attachments"]] == ids
    assert user_entry["attachments"][0]["thumb_url"] == f"/attachments/{ids[0]}/thumb"


def test_non_vision_model_warns_instead_of_dropping(wired: Wired) -> None:
    """non-vision model warns and keeps the attachments."""
    items = _upload(wired, files.png())
    ids = [i["id"] for i in items]
    wired.fake.queue(text("I cannot see images."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES, "attachment_ids": ids})
    names = _names(events)
    assert events[0][1]["model"]["vision"] is False
    assert _event(events, sse.ATTACHMENTS) == {"ids": ids, "sent_to_model": False}
    warning = _event(events, sse.WARNING)
    assert warning["code"] == sse.NO_VISION
    assert warning["attachment_ids"] == ids
    assert "kept with the message" in warning["text"]
    assert names[-1] == "done"
    assert all(not input_images(body) for body in wired.fake.bodies())

    user = _user_message(wired, session_id)
    with wired.db() as db:
        row = db.get(Attachment, ids[0])
        assert row is not None and row.message_id == user.id  # kept, not dropped
        answer = db.get(ChatMessage, events[0][1]["message_id"])
        assert answer is not None
        assert answer.image_attached is False
        assert answer.warnings[0]["code"] == sse.NO_VISION
        assert answer.warnings[0]["attachment_ids"] == ids
        assert answer.context_trace["attachments"] == {"ids": ids, "sent_to_model": False}
    # The model was told the images exist but were not sent.
    instructions = str(wired.fake.bodies()[-1].get("instructions"))
    assert "NOT sent" in instructions


def test_no_vision_warning_offers_a_one_click_switch(wired: Wired) -> None:
    _vision_on(wired, slug="plan-beta")
    with wired.db() as db:
        default = models_repo.list_for(db, PROVIDER_PLAN)
    items = _upload(wired, files.png())
    wired.fake.queue(text("ok"))
    session_id = wired.new_session()
    events = wired.turn(
        session_id, {"text": "look", "chart": SERIES, "attachment_ids": [items[0]["id"]]}
    )
    slug = events[0][1]["model"]["slug"]
    if slug == "plan-beta":
        pytest.skip("the default model already has vision")
    assert default  # models were discovered
    warning = _event(events, sse.WARNING)
    assert warning["suggestion"] == "plan-beta"
    assert warning["switch"] == {
        "url": "/settings/models/override",
        "method": "POST",
        "body": {"role": "analyst", "provider": PROVIDER_PLAN, "slug": "plan-beta"},
    }
    # The switch URL works with the CSRF header, as the chat panel will call it.
    switched = wired.client.post(
        warning["switch"]["url"],
        json=warning["switch"]["body"],
        headers={"X-CSRF-Token": wired.logged.csrf},
    )
    assert switched.status_code == 200
    assert switched.json()["slug"] == "plan-beta"


def test_images_without_text_are_accepted(wired: Wired) -> None:
    _vision_on(wired)
    items = _upload(wired, files.webp())
    wired.fake.queue(text("A chart."))
    session_id = wired.new_session()
    events = wired.turn(
        session_id, {"text": "", "chart": SERIES, "attachment_ids": [items[0]["id"]]}
    )
    assert _names(events)[-1] == "done"
    assert len(input_images(wired.fake.bodies()[-1])) == 1
    assert wired.post(f"/api/chat/{session_id}/messages", {"text": ""}).status_code == 400


def test_an_attachment_is_sent_only_once(wired: Wired) -> None:
    items = _upload(wired, files.png())
    wired.fake.queue(text("one"), text("two"))
    session_id = wired.new_session()
    body = {"text": "look", "chart": SERIES, "attachment_ids": [items[0]["id"]]}
    wired.turn(session_id, body)
    again = wired.post(f"/api/chat/{session_id}/messages", body)
    assert again.status_code == 409
    assert "already sent" in again.json()["detail"]


def test_attachment_ids_are_validated(wired: Wired) -> None:
    from app.services.attachments.limits import save_limits

    session_id = wired.new_session()
    path = f"/api/chat/{session_id}/messages"
    assert wired.post(path, {"text": "x", "attachment_ids": "abc"}).status_code == 400
    missing = "00000000-0000-4000-8000-000000000000"
    assert wired.post(path, {"text": "x", "attachment_ids": [missing]}).status_code == 404
    items = _upload(wired, files.png(), files.jpeg(), files.webp())
    ids = [i["id"] for i in items]
    assert wired.post(path, {"text": "x", "attachment_ids": [ids[0], ids[0]]}).status_code == 400
    with wired.db() as db:
        save_limits(db, {"max_files_per_message": 2})
    assert wired.post(path, {"text": "x", "attachment_ids": ids}).status_code == 413


def test_agent_reads_and_maps_an_image_in_its_turn(wired: Wired) -> None:
    from tests.integration.test_chat_api import BARS

    _vision_on(wired)
    items = _upload(wired, files.png(), caption="support I drew")
    attachment_id = items[0]["id"]
    bar = BARS[240]
    wired.fake.queue(
        tool_call("get_attachment", attachment_id=attachment_id),
        tool_call(
            "record_image_markings",
            attachment_id=attachment_id,
            summary="One support line.",
            markings=[
                {
                    "kind": "level",
                    "label": "support",
                    "price_est": bar["low"] + 0.33,
                    "time_est": int(bar["time"]),
                    "confidence": "high",
                }
            ],
        ),
        tool_call("map_image_to_chart", attachment_id=attachment_id),
        text("I see one support line; it maps to the daily chart."),
    )
    session_id = wired.new_session()
    events = wired.turn(
        session_id,
        {"text": "this is the level", "chart": SERIES, "attachment_ids": [attachment_id]},
    )
    ends = [d for n, d in events if n == "tool_end"]
    assert [e["name"] for e in ends] == [
        "get_attachment",
        "record_image_markings",
        "map_image_to_chart",
    ]
    assert all(e["ok"] for e in ends), ends
    with wired.db() as db:
        reading = db.scalars(select(ImageReading)).one()
        assert reading.attachment_id == attachment_id
        assert reading.message_id == events[0][1]["message_id"]
        assert reading.model and reading.model.endswith(events[0][1]["model"]["slug"])


def test_blind_model_cannot_record_a_reading(wired: Wired) -> None:
    items = _upload(wired, files.png())
    attachment_id = items[0]["id"]
    wired.fake.queue(
        tool_call(
            "record_image_markings",
            attachment_id=attachment_id,
            markings=[{"kind": "level", "price_est": 1000}],
        ),
        text("I cannot see it."),
    )
    session_id = wired.new_session()
    events = wired.turn(
        session_id, {"text": "look", "chart": SERIES, "attachment_ids": [attachment_id]}
    )
    end = _event(events, "tool_end")
    assert end["ok"] is False
    with wired.db() as db:
        assert db.scalars(select(ImageReading)).first() is None


def test_resend_after_a_model_switch_sends_the_same_images(wired: Wired) -> None:
    """The no_vision 'send again' path: same images, the first message keeps its own."""
    items = _upload(wired, files.png(), caption="my levels")
    ids = [i["id"] for i in items]
    wired.fake.queue(text("I cannot see images."), text("Now I can."))
    session_id = wired.new_session()
    first = wired.turn(session_id, {"text": "look", "chart": SERIES, "attachment_ids": ids})
    answer_id = first[0][1]["message_id"]
    _vision_on(wired)

    body = {"text": "look", "chart": SERIES, "attachment_ids": ids}
    # Without resend_of the ids are already sent.
    assert wired.post(f"/api/chat/{session_id}/messages", body).status_code == 409
    # resend_of must name an answer of this chat.
    other = wired.new_session()
    bad = wired.post(f"/api/chat/{other}/messages", {**body, "resend_of": answer_id})
    assert bad.status_code == 400

    events = wired.turn(session_id, {**body, "resend_of": answer_id})
    sent = _event(events, sse.ATTACHMENTS)
    assert sent["sent_to_model"] is True
    assert len(sent["ids"]) == 1 and sent["ids"][0] != ids[0]
    assert len(input_images(wired.fake.bodies()[-1])) == 1
    with wired.db() as db:
        original = db.get(Attachment, ids[0])
        copy = db.get(Attachment, sent["ids"][0])
        assert original is not None and copy is not None
        assert original.message_id != copy.message_id  # the first message keeps its image
        assert copy.path == original.path and copy.caption == "my levels"

    history = wired.client.get(f"/api/chat/sessions/{session_id}").json()["messages"]
    users = [m for m in history if m["role"] == "user"]
    assert [m["images_sent_to_model"] for m in users] == [False, True]
    assert [m["attachments"][0]["caption"] for m in users] == ["my levels", "my levels"]
