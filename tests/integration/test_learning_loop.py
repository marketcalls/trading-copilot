"""The learning loop's Capture step, end to end through the app.

The spec's scenario: the Analyst (a scripted fake model) proposes a zone;
the user drags it on the chart; then the user sends an explanation with a
marked-up image in the same turn, and the agent records its reading of
that image. Afterwards one lesson holds the context, the agent message,
the edit with its diff, the explanation and the image with the agent's
reading. Nothing leaves the process: the model is the fake Responses
server, bars come from FakeOhlcv.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents import sse
from app.config import Settings
from app.db.models import ChatMessage
from app.db.models.attachment import ImageReading
from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.db.repositories import llm_models as models_repo
from app.main import create_app
from app.services.llm.base import PROVIDER_PLAN
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.service import LlmService
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fakes.fake_responses import FakeResponses, StaticCredential, text, tool_call
from tests.fixtures import image_files
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(260)
PLAN_TOKEN = "fake-plan-token-loop"  # made up for tests
SERIES = {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D"}
EXPLANATION = "I moved the zone up because the real base is the top of the wick cluster."
BRIEF = (
    "## Facts\n- The chart is RELIANCE NSE on D [tr_1].\n"
    "## Interpretation\nPrice is basing above demand.\nConfidence: medium\n"
    "## Drawings proposed\n- Demand zone.\n## Applied\nNone.\n## Note\nNot financial advice.\n"
)


class Loop:
    def __init__(self, logged: LoggedIn, fake: FakeResponses) -> None:
        self.logged = logged
        self.fake = fake

    @property
    def client(self) -> TestClient:
        return self.logged.client

    @property
    def app(self) -> FastAPI:
        return self.client.app  # type: ignore[return-value]

    def db(self) -> Any:
        return self.app.state.session_factory()

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self.client.post(path, json=body or {}, headers={"X-CSRF-Token": self.logged.csrf})

    def turn(self, session_id: str, body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        response = self.post(f"/api/chat/{session_id}/messages", body)
        assert response.status_code == 200, response.text
        return sse.parse_stream(response.text)


@pytest.fixture
def loop(settings: Settings, db_path: Any) -> Iterator[Loop]:
    app = create_app(settings)
    install_fakes(app, FakeOpenAlgo())
    fake = FakeResponses()
    credential = StaticCredential(PLAN_TOKEN)
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        app.state.ohlcv_service = FakeOhlcv(BARS)
        app.state.copilot_clock = lambda: after_last(BARS)
        app.state.llm_service = LlmService(
            app.state.session_factory,
            app.state.secrets_service,
            providers=[
                ChatGptPlanProvider(credential=credential, async_inner=fake.async_transport()),
                OpenAIKeyProvider(
                    app.state.session_factory,
                    app.state.secrets_service,
                    async_inner=fake.async_transport(),
                ),
            ],
        )
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
        csrf = login_as(client, user.id)
        refreshed = client.post(
            "/settings/models/refresh", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}
        )
        assert refreshed.status_code == 200
        # The chosen model can see images (its image test passed).
        with app.state.session_factory() as db:
            for row in models_repo.list_for(db, PROVIDER_PLAN):
                row.vision_probe = "passed"
            db.commit()
        yield Loop(LoggedIn(client=client, user=user, csrf=csrf), fake)


def _zone() -> dict[str, Any]:
    span = BARS[240:251]
    return {
        "tool": "zone",
        "semantic": "demand",
        "label": "Demand base",
        "points": [
            {"time": span[0]["time"], "price": max(b["high"] for b in span)},
            {"time": span[-1]["time"], "price": min(b["low"] for b in span)},
        ],
    }


def test_proposal_drag_explanation_and_image_become_one_lesson(loop: Loop) -> None:
    session_id = loop.post("/api/chat/sessions").json()["id"]

    # 1. The agent proposes a zone.
    loop.fake.queue(
        tool_call("get_chart_state"),
        tool_call("draw_annotations", annotations=[_zone()], evidence=["tr_1"]),
        text(BRIEF),
    )
    first = loop.turn(session_id, {"text": "Where is demand on this chart?", "chart": SERIES})
    agent_message_id = first[0][1]["message_id"]
    (created,) = next(d for n, d in first if n == "annotations")["created"]
    assert not [d for n, d in first if n == "lesson"]

    # 2. The user drags the lower edge up on the chart.
    annotation = loop.client.get(
        "/api/chart/annotations", params={**SERIES, "timeframe": "D"}
    ).json()
    item = next(a for a in annotation["annotations"] if a["id"] == created)
    points = [{"time": p["time"], "price": p["price"]} for p in item["points"]]
    low_index = 0 if points[0]["price"] < points[1]["price"] else 1
    points[low_index]["price"] = round(points[low_index]["price"] + 6.0, 2)
    edited = loop.post(
        f"/api/chart/annotations/{created}/edit", {"version": item["version"], "points": points}
    )
    assert edited.status_code == 200, edited.text

    # 3. The explanation with a marked-up image, in one turn; the agent reads it.
    upload = loop.client.post(
        "/api/attachments",
        files=[("files", ("markup.png", image_files.png(), "image/png"))],
        data={"caption": "Where the base really is"},
        headers={"X-CSRF-Token": loop.logged.csrf},
    )
    assert upload.status_code == 201, upload.text
    attachment_id = upload.json()["attachments"][0]["id"]
    zone_points = _zone()["points"]
    loop.fake.queue(
        tool_call(
            "record_image_markings",
            attachment_id=attachment_id,
            markings=[
                {
                    "kind": "zone",
                    "label": "Base",
                    "price_range_est": [zone_points[1]["price"] + 6, zone_points[0]["price"]],
                    "time_range_est": [zone_points[0]["time"], zone_points[1]["time"]],
                    "confidence": "medium",
                    "notes": "box drawn over the wick cluster",
                }
            ],
            summary="A demand box over the wick cluster.",
        ),
        text("I see a demand box over the wick cluster. Is the top at the wick high?"),
    )
    second = loop.turn(
        session_id, {"text": EXPLANATION, "chart": SERIES, "attachment_ids": [attachment_id]}
    )
    names = [n for n, _ in second]
    assert "error" not in names, second
    lesson_events = [d for n, d in second if n == "lesson"]
    assert lesson_events and lesson_events[-1]["action"] == "updated"
    assert names.index("lesson") < names.index("done")
    user_message_id = None
    with loop.db() as db:
        answer = db.get(ChatMessage, second[0][1]["message_id"])
        user_message_id = db.scalar(
            select(ChatMessage.id).where(
                ChatMessage.session_id == session_id,
                ChatMessage.role == "user",
                ChatMessage.seq == answer.seq - 1,
            )
        )

        (lesson,) = db.scalars(select(Lesson)).all()
        assert lesson.id == lesson_events[-1]["lesson_id"]
        # Context.
        assert (lesson.symbol, lesson.exchange, lesson.timeframe) == ("RELIANCE", "NSE", "D")
        assert lesson.session_id == session_id
        assert lesson.chart_state is not None and lesson.chart_state_version is not None
        assert created in [a["id"] for a in lesson.chart_state["annotations"]]
        # What the agent did.
        assert lesson.agent_message_id == agent_message_id
        # What the user corrected, with the geometric difference.
        items = db.scalars(
            select(LessonItem).where(LessonItem.lesson_id == lesson.id).order_by(LessonItem.id)
        ).all()
        assert [i.kind for i in items] == ["edit", "image"]
        diff = items[0].diff
        assert diff["timeframe"] == "D"
        moved = diff["points"][low_index]
        assert moved["delta_price"] == pytest.approx(6.0, abs=0.05)
        assert moved["delta_time_bars"] == 0
        assert diff["points"][1 - low_index]["delta_price"] == 0
        # The explanation, from the user's own words.
        assert lesson.user_message_ids == [user_message_id]
        assert "real base is the top of the wick cluster" in (lesson.explanation or "")
        # The image with the agent's reading.
        (link,) = db.scalars(select(LessonAttachment)).all()
        assert link.attachment_id == attachment_id
        assert link.caption == "Where the base really is"
        reading = db.get(ImageReading, link.agent_reading_id)
        assert reading is not None and reading.markings[0]["kind"] == "zone"
        assert reading.model and reading.model.endswith(answer.model_slug)

    # The lesson API shows the same lesson, with images via authenticated URLs only.
    detail = loop.client.get(f"/api/lessons/{lesson.id}").json()
    assert detail["agent_message"]["id"] == agent_message_id
    assert detail["items"][0]["diff_rows"][low_index]["price"] == pytest.approx(6.0, abs=0.05)
    (image,) = detail["attachments"]
    assert image["thumb_url"] == f"/attachments/{attachment_id}/thumb"
    assert image["reading"]["markings"][0]["label"] == "Base"
    assert "path" not in image and "llm_path" not in image
    page = loop.client.get(f"/lessons/{lesson.id}")
    assert page.status_code == 200
    assert f"/attachments/{attachment_id}/thumb" in page.text
    assert "real base is the top of the wick cluster" in page.text

    # The chat transcript names the lesson on the answer that saved it.
    transcript = loop.client.get(f"/api/chat/sessions/{session_id}").json()
    answers = [m for m in transcript["messages"] if m["role"] == "assistant"]
    assert {"lesson_id": lesson.id, "title": lesson.title} in answers[0]["lessons"]
    assert {"lesson_id": lesson.id, "title": lesson.title} in answers[1]["lessons"]


def test_a_chat_revision_through_the_model_is_captured(loop: Loop) -> None:
    session_id = loop.post("/api/chat/sessions").json()["id"]
    loop.fake.queue(
        tool_call("get_chart_state"),
        tool_call("draw_annotations", annotations=[_zone()], evidence=["tr_1"]),
        text(BRIEF),
    )
    first = loop.turn(session_id, {"text": "Mark demand", "chart": SERIES})
    (created,) = next(d for n, d in first if n == "annotations")["created"]
    upper = _zone()["points"][0]["price"]
    instruction = f"Move the upper edge to {upper + 5:.2f}, the wick top is the real supply"
    loop.fake.queue(
        tool_call(
            "revise_annotation",
            annotation_id=created,
            changes=[{"edge": "upper", "price": round(upper + 5, 2)}],
        ),
        text("Done: the upper edge is moved."),
    )
    second = loop.turn(session_id, {"text": instruction, "chart": SERIES})
    names = [n for n, _ in second]
    assert "error" not in names
    tool_end = next(d for n, d in second if n == "tool_end")
    assert tool_end["name"] == "revise_annotation" and tool_end["ok"], tool_end
    assert ("chart_changed" in names) and ("lesson" in names)
    with loop.db() as db:
        (lesson,) = db.scalars(select(Lesson)).all()
        (item,) = db.scalars(select(LessonItem)).all()
        assert item.kind == "chat_revision"
        assert item.reason == instruction
        assert item.diff["via"] == "chat"
        assert lesson.explanation and "real supply" in lesson.explanation


def test_teach_mode_turn_records_a_lesson_note(loop: Loop) -> None:
    session_id = loop.post("/api/chat/sessions").json()["id"]
    toggled = loop.post(f"/api/chat/sessions/{session_id}/teach", {"on": True})
    assert toggled.json() == {"session_id": session_id, "teach_mode": True}
    loop.fake.queue(
        tool_call(
            "record_lesson_note",
            title="Demand starts at the base candle",
            text="A demand zone starts at the last down candle before the impulse up.",
        ),
        text("Noted as 'Demand starts at the base candle'. You can edit the title."),
    )
    events = loop.turn(
        session_id,
        {"text": "Demand zones start at the last down candle before the move.", "chart": SERIES},
    )
    lessons = [d for n, d in events if n == "lesson"]
    assert lessons and lessons[0]["title"] == "Demand starts at the base candle"
    # Teach mode reached the model's instructions.
    instructions = str(loop.fake.bodies()[0].get("instructions", ""))
    assert "Teach mode is on" in instructions
    with loop.db() as db:
        (lesson,) = db.scalars(select(Lesson)).all()
        assert lesson.teach is True
        (item,) = db.scalars(select(LessonItem)).all()
        assert item.kind == "note"
