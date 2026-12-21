"""Chat API end to end: a scripted model drives the Analyst through its tools.

The model is the fake Responses server (tests/fakes/fake_responses.py) in
memory, bars come from FakeOhlcv and the gateway from the fake SDK, so
nothing leaves the process. The script follows a real turn: read the chart
state, find balance zones, draw (one anchor valid, one off the bar grid,
then a corrected retry), render a table, then stream the brief.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Iterator
from datetime import UTC, datetime, time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.openalgo import exchanges
from app.agents import sse
from app.config import Settings
from app.db.models import Annotation, ChatBlock, ChatMessage, ChatToolResult, ModelUse
from app.db.repositories import llm_models as models_repo
from app.main import create_app
from app.services.llm.base import PROVIDER_PLAN
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.service import LlmService
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fakes.fake_responses import (
    FakeResponses,
    StaticCredential,
    input_images,
    text,
    text_then_tool,
    tool_call,
    tool_calls,
)
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(260)
PLAN_TOKEN = "fake-plan-token-chat"  # made up for tests
SERIES = {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D"}

FINAL_TEXT = (
    "## Facts\n"
    "- The chart is RELIANCE NSE on D [tr_1].\n"
    "- Balance zones were measured on the visible range [tr_2].\n"
    "## Interpretation\n"
    "Price is rotating inside a range.\n"
    "Confidence: medium\n"
    "## Drawings proposed\n"
    "- Support line at the last swing low.\n"
    "## Applied\n"
    "None.\n"
    "## Note\n"
    "This is not financial advice.\n"
)


class Wired:
    def __init__(self, logged: LoggedIn, fake: FakeResponses, credential: StaticCredential):
        self.logged = logged
        self.fake = fake
        self.credential = credential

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

    def new_session(self) -> str:
        response = self.post("/api/chat/sessions", {})
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    def turn(self, session_id: str, body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        response = self.post(f"/api/chat/{session_id}/messages", body)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        return sse.parse_stream(response.text)


@pytest.fixture
def wired(settings: Settings, db_path: Any) -> Iterator[Wired]:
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
        wired = Wired(LoggedIn(client=client, user=user, csrf=csrf), fake, credential)
        # Model discovery, as the Settings page refresh does it.
        refreshed = client.post(
            "/settings/models/refresh", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}
        )
        assert refreshed.status_code == 200
        yield wired


def _hline(index: int, time_override: int | None = None) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": "support",
        "points": [{"time": time_override or bar["time"], "price": bar["low"]}],
        "label": "Swing low support",
    }


def _off_grid(index: int) -> int:
    """UTC midnight of a bar's IST date: not a bar open time on D."""
    day = exchanges.ist_date(BARS[index]["time"])
    return int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())


def _script_full_turn(fake: FakeResponses) -> None:
    fake.queue(
        tool_call("get_chart_state"),
        tool_call("detect_balance_zones"),
        tool_call(
            "draw_annotations",
            annotations=[_hline(240), _hline(220, time_override=_off_grid(220))],
            evidence=["tr_2"],
        ),
        tool_call("draw_annotations", annotations=[_hline(220)], evidence=["tr_2"]),
        tool_call(
            "render_table",
            spec={
                "title": "Balance zones",
                "result_id": "tr_2",
                "path": "zones",
                "columns": [
                    {"key": "high", "label": "High", "format": "price"},
                    {"key": "low", "label": "Low", "format": "price"},
                    {"key": "touches_high", "label": "Touches high", "format": "integer"},
                ],
            },
        ),
        text(*[FINAL_TEXT[i : i + 40] for i in range(0, len(FINAL_TEXT), 40)]),
    )


def _names(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [name for name, _ in events]


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _image_body() -> dict[str, str]:
    return {"mime_type": "image/png", "data": base64.b64encode(_png()).decode("ascii")}


# Auth and validation.


def test_chat_api_requires_login(client: TestClient) -> None:
    assert client.get("/api/chat/sessions").status_code == 401
    assert client.get("/api/chat/blocks/x").status_code == 401


def test_posts_need_the_csrf_header(wired: Wired) -> None:
    response = wired.client.post("/api/chat/sessions", json={})
    assert response.status_code == 403
    session_id = wired.new_session()
    response = wired.client.post(f"/api/chat/{session_id}/messages", json={"text": "hi"})
    assert response.status_code == 403


def test_message_validation(wired: Wired) -> None:
    session_id = wired.new_session()
    assert wired.post(f"/api/chat/{session_id}/messages", {"text": "  "}).status_code == 400
    assert wired.post("/api/chat/nope/messages", {"text": "hi"}).status_code == 404
    bad_image = {"text": "hi", "image": {"mime_type": "image/gif", "data": "AAAA"}}
    assert wired.post(f"/api/chat/{session_id}/messages", bad_image).status_code == 400
    fake_png = {"text": "hi", "image": {"mime_type": "image/png", "data": "AAAA"}}
    assert wired.post(f"/api/chat/{session_id}/messages", fake_png).status_code == 400
    bad_symbol = {"text": "hi", "chart": {"symbol": "<b>", "exchange": "NSE"}}
    assert wired.post(f"/api/chat/{session_id}/messages", bad_symbol).status_code == 400


def test_sessions_are_listed_with_the_model(wired: Wired) -> None:
    session_id = wired.new_session()
    body = wired.client.get("/api/chat/sessions").json()
    assert [s["id"] for s in body["sessions"]] == [session_id]
    assert body["model"]["provider"] == PROVIDER_PLAN
    assert body["model"]["slug"]
    assert body["model"]["vision"] is False


# The full scripted turn.


def test_full_turn_streams_persists_and_traces(wired: Wired) -> None:
    _script_full_turn(wired.fake)
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "Where are the balance zones?", "chart": SERIES})
    names = _names(events)

    assert names[0] == "start"
    assert names[-1] == "done"
    assert "error" not in names
    start = events[0][1]
    message_id = start["message_id"]
    assert start["model"]["provider"] == PROVIDER_PLAN
    slug = start["model"]["slug"]
    assert start["model"]["vision"] is False

    tool_ends = [data for name, data in events if name == "tool_end"]
    assert [t["name"] for t in tool_ends] == [
        "get_chart_state",
        "detect_balance_zones",
        "draw_annotations",
        "draw_annotations",
        "render_table",
    ]
    assert [t["result_id"] for t in tool_ends] == ["tr_1", "tr_2", "tr_3", "tr_4", "tr_5"]
    assert all(t["ok"] for t in tool_ends), tool_ends
    # Every tool_start comes before its tool_end, matched by call id.
    for index, (name, data) in enumerate(events):
        if name == "tool_end":
            starts = [i for i, (n, d) in enumerate(events) if n == "tool_start"]
            assert any(events[i][1]["call_id"] == data["call_id"] and i < index for i in starts)

    annotation_events = [data for name, data in events if name == "annotations"]
    assert len(annotation_events) == 2
    first, retry = annotation_events
    assert len(first["created"]) == 1 and len(first["rejected"]) == 1
    assert first["rejected"][0]["index"] == 1
    assert len(retry["created"]) == 1 and retry["rejected"] == []
    # Side events follow the tool_end of the call that raised them.
    first_draw_end = names.index("tool_end", names.index("tool_start", names.index("tool_end", 1)))
    assert names.index("annotations") > first_draw_end

    blocks = [data for name, data in events if name == "block"]
    assert len(blocks) == 1 and blocks[0]["kind"] == "table"
    assert blocks[0]["html_url"] == f"/api/chat/blocks/{blocks[0]['block_id']}"
    assert names.index("block") > names.index(
        "tool_end", len(names) - 1 - names[::-1].index("tool_start")
    )

    deltas = "".join(data["text"] for name, data in events if name == "delta")
    assert deltas == FINAL_TEXT
    assert names.index("delta") > names.index("block")
    done = events[-1][1]
    assert done["message_id"] == message_id and done["status"] == "complete"
    assert done["usage"]["total_tokens"] > 0
    assert isinstance(done["latency_ms"], int)

    # The rejected anchor came back to the model with its hints.
    bodies = wired.fake.bodies()
    rejected_output = _function_output(bodies[3], "draw_annotations")
    assert "rejected" in rejected_output and "nearest_bar_times" in rejected_output

    with wired.db() as db:
        message = db.get(ChatMessage, message_id)
        assert message is not None
        assert message.status == "complete"
        assert message.model_provider == PROVIDER_PLAN and message.model_slug == slug
        assert message.content == FINAL_TEXT
        assert message.confidence == "medium"
        assert message.interpretation and "rotating" in message.interpretation
        assert [f["result_ids"] for f in message.facts] == [["tr_1"], ["tr_2"]]
        assert all(f["verified"] for f in message.facts)
        assert message.applied == {"memories": [], "best_practices": [], "skills": []}
        assert message.chart_symbol == "RELIANCE" and message.chart_timeframe == "D"
        assert message.chart_state_version is not None
        assert message.latency_ms is not None and message.usage
        assert [c["result_id"] for c in message.tool_calls] == [
            "tr_1",
            "tr_2",
            "tr_3",
            "tr_4",
            "tr_5",
        ]
        assert message.tool_calls[2]["args"]["evidence"] == ["tr_2"]
        created_ids = message.annotations["created"]
        assert len(created_ids) == 2 and len(message.annotations["rejected"]) == 1

        annotations = db.scalars(select(Annotation).where(Annotation.id.in_(created_ids))).all()
        assert len(annotations) == 2
        for row in annotations:
            assert row.author == "agent" and row.status == "proposed"
            assert row.source["model"] == f"{PROVIDER_PLAN}/{slug}"
            assert row.source["run_id"] == message.run_id
            assert row.source["evidence"] == ["tr_2"]

        results = db.scalars(
            select(ChatToolResult).where(ChatToolResult.message_id == message_id)
        ).all()
        assert [r.result_id for r in results] == ["tr_1", "tr_2", "tr_3", "tr_4", "tr_5"]
        uses = models_repo.uses_for(db, "chat_message", message_id)
        assert len(uses) == 1
        assert uses[0].provider == PROVIDER_PLAN and uses[0].slug == slug
        assert uses[0].total_tokens and uses[0].total_tokens > 0
        assert db.scalars(select(ModelUse)).all()

    # The stored chat reads back with its trace and its block.
    stored = wired.client.get(f"/api/chat/sessions/{session_id}").json()
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant"]
    assistant = stored["messages"][1]
    assert assistant["brief"]["confidence"] == "medium"
    assert assistant["blocks"][0]["block_id"] == blocks[0]["block_id"]
    assert '<span class="cite">[tr_1]</span>' in assistant["html"]
    assert stored["title"] == "Where are the balance zones?"


def _function_output(body: dict[str, Any], name: str) -> str:
    """The latest function_call_output in a Responses request body."""
    outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
    assert outputs, f"no tool output for {name}"
    return str(outputs[-1]["output"])


def test_table_block_values_come_from_the_stored_result(wired: Wired) -> None:
    _script_full_turn(wired.fake)
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "zones", "chart": SERIES})
    block = next(data for name, data in events if name == "block")
    html = wired.client.get(block["html_url"])
    assert html.status_code == 200
    assert "<script" not in html.text
    assert "Balance zones" in html.text and "Source: tr_2" in html.text
    with wired.db() as db:
        row = db.get(ChatBlock, block["block_id"])
        assert row is not None
        zones = db.scalars(
            select(ChatToolResult).where(
                ChatToolResult.message_id == row.message_id, ChatToolResult.result_id == "tr_2"
            )
        ).one()
        expected_rows = len(zones.data.get("zones") or [])
        assert row.payload["total_rows"] == expected_rows


def test_chart_block_and_its_data(wired: Wired) -> None:
    wired.fake.queue(
        tool_call("get_ohlcv", bars=120),
        tool_calls(("compute_indicator", {"name": "ema", "params": {"period": 20}, "bars": 120})),
        tool_call(
            "render_chart",
            spec={
                "title": "RELIANCE daily",
                "bars_result_id": "tr_1",
                "indicators": [{"result_id": "tr_2"}],
                "annotations": "chart",
            },
        ),
        text("Here is the chart [tr_1]."),
    )
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "chart", "chart": SERIES})
    ends = [data for name, data in events if name == "tool_end"]
    assert all(e["ok"] for e in ends), [e["summary"] for e in ends]
    block = next(data for name, data in events if name == "block")
    assert block["kind"] == "chart"
    html = wired.client.get(block["html_url"]).text
    assert "data-chat-chart" in html and "data-open-in-workspace" in html
    assert f'data-data-url="/api/chat/blocks/{block["block_id"]}/data?chart=0"' in html
    assert 'data-symbol="RELIANCE"' in html and 'data-timeframe="D"' in html
    data = wired.client.get(f"/api/chat/blocks/{block['block_id']}/data").json()
    assert data["symbol"] == "RELIANCE" and data["timeframe"] == "D"
    assert len(data["bars"]) == 120
    assert data["bars"][-1]["close"] == BARS[-1]["close"]
    assert data["indicators"] and data["indicators"][0]["outputs"]
    assert wired.client.get(f"/api/chat/blocks/{block['block_id']}/data?chart=3").status_code == 404


def test_blocks_are_private_to_their_owner(wired: Wired) -> None:
    assert wired.client.get("/api/chat/blocks/missing").status_code == 404
    assert wired.client.get("/api/chat/sessions/missing").status_code == 404


# Gating and errors.


def test_non_vision_model_warns_and_does_not_send_the_image(wired: Wired) -> None:
    wired.fake.queue(text("No image here."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES, "image": _image_body()})
    names = _names(events)
    assert names[:2] == ["start", "warning"]
    warning = events[1][1]
    assert warning["code"] == "no_vision"
    assert "The image was not sent" in warning["text"]
    assert names[-1] == "done"
    assert all(not input_images(body) for body in wired.fake.bodies())
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None
        # The user's message had an image; the answer records it was not sent.
        assert message.image_attached is False
        assert message.warnings[0]["code"] == "no_vision"
        user_row = db.scalars(
            select(ChatMessage).where(
                ChatMessage.session_id == session_id, ChatMessage.role == "user"
            )
        ).one()
        assert user_row.image_attached is True


def test_held_back_image_still_warns_for_a_non_vision_model(wired: Wired) -> None:
    """The browser held the image back (image_requested): the turn still says why."""
    wired.fake.queue(text("Reading the chart state only."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES, "image_requested": True})
    names = _names(events)
    assert names[:2] == ["start", "warning"]
    assert events[1][1]["code"] == "no_vision"
    assert names[-1] == "done"
    bad = {"text": "look", "chart": SERIES, "image_requested": "yes"}
    assert wired.post(f"/api/chat/{session_id}/messages", bad).status_code == 400


def test_no_warning_without_an_image_request(wired: Wired) -> None:
    wired.fake.queue(text("Fine."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES})
    assert "warning" not in _names(events)


def test_vision_model_gets_the_image(wired: Wired) -> None:
    with wired.db() as db:
        for row in models_repo.list_for(db, PROVIDER_PLAN):
            row.vision_probe = "passed"
        db.commit()
    wired.fake.queue(text("I see the chart."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES, "image": _image_body()})
    assert events[0][1]["model"]["vision"] is True
    assert "warning" not in _names(events)
    assert input_images(wired.fake.bodies()[-1]) == [_png()]


def test_not_signed_in_is_an_error_event(wired: Wired) -> None:
    wired.credential.token = None
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    assert _names(events) == ["error"]
    assert events[0][1]["code"] == "not_signed_in"
    assert PLAN_TOKEN not in str(events)
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None and message.status == "error"
        assert message.error["code"] == "not_signed_in"


def test_no_order_tools_are_offered_to_the_model(wired: Wired) -> None:
    from app.agents.safety import looks_like_trading

    wired.fake.queue(text("ok"))
    session_id = wired.new_session()
    wired.turn(session_id, {"text": "hi", "chart": SERIES})
    body = wired.fake.bodies()[-1]
    names = [tool["name"] for tool in body.get("tools", [])]
    assert "draw_annotations" in names and "render_table" in names
    assert not [n for n in names if looks_like_trading(n)]
    assert PLAN_TOKEN not in str(body)


def test_context_reaches_the_model(wired: Wired) -> None:
    wired.fake.queue(text("ok"))
    session_id = wired.new_session()
    wired.turn(session_id, {"text": "hi", "chart": SERIES})
    body = wired.fake.bodies()[-1]
    blob = str(body)
    assert "Current context" in blob and "RELIANCE" in blob
    assert "not financial advice" in blob.lower()


def test_history_is_kept_between_turns(wired: Wired) -> None:
    wired.fake.queue(text("First answer."), text("Second answer."))
    session_id = wired.new_session()
    wired.turn(session_id, {"text": "first question", "chart": SERIES})
    wired.turn(session_id, {"text": "second question", "chart": SERIES})
    second = str(wired.fake.bodies()[-1])
    assert "first question" in second and "First answer." in second
    stored = wired.client.get(f"/api/chat/sessions/{session_id}").json()
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant", "user", "assistant"]


def test_stop_without_a_running_turn(wired: Wired) -> None:
    session_id = wired.new_session()
    response = wired.post(f"/api/chat/{session_id}/stop")
    assert response.status_code == 200 and response.json() == {"stopped": False}
    assert wired.post("/api/chat/missing/stop").status_code == 404


def test_model_refusal_is_an_error_with_the_reason(wired: Wired) -> None:
    from tests.fakes.fake_responses import error

    # A 400 is not retried (a 429 would be, and the next scripted reply used).
    wired.fake.queue(error(400, "model_not_supported", "This model is not available."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    names = _names(events)
    assert names[0] == "start" and names[-1] == "error"
    failure = events[-1][1]
    assert failure["code"] in {"plan_error", "model_error"}
    assert failure["text"] == "HTTP 400: This model is not available."
    assert PLAN_TOKEN not in str(events)
    with wired.db() as db:
        message = db.get(ChatMessage, failure["message_id"])
        assert message is not None and message.status == "error"


def test_a_second_turn_while_one_runs_is_refused(wired: Wired) -> None:
    from app.agents.runner import TurnRegistry

    session_id = wired.new_session()
    registry: TurnRegistry = wired.app.state.chat_turns
    turn = registry.begin(session_id)
    try:
        response = wired.post(f"/api/chat/{session_id}/messages", {"text": "hi", "chart": SERIES})
        assert response.status_code == 409
        stop = wired.post(f"/api/chat/{session_id}/stop")
        assert stop.json()["stopped"] is True and turn.stop.is_set()
    finally:
        registry.end(turn)


def test_plan_capability_error_is_a_plan_error(wired: Wired) -> None:
    from tests.fakes.fake_responses import error

    wired.fake.queue(error(400, "subscription_sharing_unsupported_capability"))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    failure = events[-1][1]
    assert events[-1][0] == "error" and failure["code"] == "plan_error"
    assert "Choose another model" in failure["text"]


def test_chart_block_shows_this_turns_drawings(wired: Wired) -> None:
    wired.fake.queue(
        tool_call("get_ohlcv", bars=60),
        tool_call("draw_annotations", annotations=[_hline(240)]),
        tool_call(
            "render_chart",
            spec={"title": "With drawings", "bars_result_id": "tr_1", "annotations": "this_turn"},
        ),
        text("Drawn."),
    )
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "draw", "chart": SERIES})
    created = next(data for name, data in events if name == "annotations")["created"]
    block = next(data for name, data in events if name == "block")
    data = wired.client.get(f"/api/chat/blocks/{block['block_id']}/data?theme=dark").json()
    assert [a["id"] for a in data["annotations"]] == created
    assert data["annotations"][0]["native"]


# Review regressions.


def test_preamble_before_a_tool_call_keeps_the_facts(wired: Wired) -> None:
    """Text, then a function call, then the brief (Agno joins them without a break)."""
    brief = (
        "## Facts\n- The chart is RELIANCE NSE on D [tr_1].\n\n## Interpretation\n"
        "Sideways.\nConfidence: medium\n"
    )
    wired.fake.queue(
        text_then_tool("Let me pull the chart state first.", "get_chart_state"), text(brief)
    )
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "state?", "chart": SERIES})
    assert _names(events)[-1] == "done"
    deltas = "".join(d["text"] for n, d in events if n == "delta")
    assert "first.\n\n## Facts" in deltas
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None
        assert [f["result_ids"] for f in message.facts] == [["tr_1"]]
        assert message.facts[0]["verified"] is True
        assert message.confidence == "medium"
    stored = wired.client.get(f"/api/chat/sessions/{session_id}").json()
    assert "first.## Facts" not in stored["messages"][1]["html"]


def test_result_ids_are_unique_across_the_turns_of_a_chat(wired: Wired) -> None:
    wired.fake.queue(
        tool_call("get_chart_state"),
        tool_call("detect_balance_zones"),
        text("## Facts\n- Zones [tr_2]\n## Interpretation\nRange."),
        tool_call("get_chart_state"),
        # An id copied from the previous answer: not a result of this one.
        tool_call(
            "render_table",
            spec={
                "title": "D zones",
                "result_id": "tr_2",
                "path": "zones",
                "columns": [{"key": "high", "label": "High", "format": "price"}],
            },
        ),
        text("## Facts\n- Old zone 1505.5 [tr_2]\n- Chart [tr_3]\n## Interpretation\nOk."),
    )
    session_id = wired.new_session()
    first = wired.turn(session_id, {"text": "zones", "chart": SERIES})
    assert [d["result_id"] for n, d in first if n == "tool_end"] == ["tr_1", "tr_2"]
    second = wired.turn(session_id, {"text": "table those", "chart": SERIES})
    ends = [d for n, d in second if n == "tool_end"]
    assert [e["result_id"] for e in ends] == ["tr_3", "tr_4"]
    assert ends[1]["ok"] is False and "earlier answers" in ends[1]["summary"]
    assert "block" not in _names(second)
    with wired.db() as db:
        message = db.get(ChatMessage, second[0][1]["message_id"])
        assert message is not None
        assert [(f["result_ids"], f["verified"]) for f in message.facts] == [
            (["tr_2"], False),
            (["tr_3"], True),
        ]


def test_held_back_image_with_a_vision_model_is_not_silent(wired: Wired) -> None:
    with wired.db() as db:
        for row in models_repo.list_for(db, PROVIDER_PLAN):
            row.vision_probe = "passed"
        db.commit()
    wired.fake.queue(text("Reading the chart state only."))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "look", "chart": SERIES, "image_requested": True})
    assert events[0][1]["model"]["vision"] is True
    warning = next(d for n, d in events if n == "warning")
    assert warning["code"] == "image_not_attached"
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None and message.warnings[0]["code"] == "image_not_attached"


def test_live_visible_range_is_used_and_recorded(wired: Wired) -> None:
    wired.fake.queue(text("ok"))
    session_id = wired.new_session()
    start, end = BARS[-40]["time"], BARS[-10]["time"]
    chart = {**SERIES, "visible_range": {"from": start, "to": end}}
    events = wired.turn(session_id, {"text": "visible range?", "chart": chart})
    assert _names(events)[-1] == "done"
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None and message.context_trace is not None
        used = message.context_trace["visible_range"]
        assert used == {"from": start, "to": end, "source": "browser"}
        visible = message.context_trace["summaries"][0]
        assert visible["role"] == "visible_range"
        assert visible["from"] >= start and visible["to"] <= end
    blob = str(wired.fake.bodies()[-1])
    assert '"source":"browser"' in blob
    stored = wired.client.get(f"/api/chat/sessions/{session_id}").json()
    assert stored["messages"][1]["context"]["visible_range"]["source"] == "browser"


@pytest.mark.parametrize(
    "bad",
    [
        {"from": 10, "to": 5},
        {"from": "a", "to": 5},
        {"from": True, "to": 5},
        {"from": 1, "to": 9_999_999_999_999},
        [1, 2],
    ],
)
def test_bad_visible_range_is_refused(wired: Wired, bad: Any) -> None:
    session_id = wired.new_session()
    body = {"text": "hi", "chart": {**SERIES, "visible_range": bad}}
    assert wired.post(f"/api/chat/{session_id}/messages", body).status_code == 400


def test_done_carries_the_parsed_confidence(wired: Wired) -> None:
    wired.fake.queue(text("## Facts\n- x [tr_9]\n## Interpretation\nUp.\nConfidence: moderate"))
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    assert events[-1][1]["confidence"] == "medium"
    with wired.db() as db:
        message = db.get(ChatMessage, events[0][1]["message_id"])
        assert message is not None and message.confidence == "medium"


# Acceptance fix: the plan's usage limit arrives as an error event inside an
# HTTP 200 stream. It must be a plan_error with this app's sentence, the reset
# time when the server gives one, and a one-click link to the API key form.


def test_plan_usage_limit_in_the_stream_is_a_plan_error_with_reset_and_key_action(
    wired: Wired,
) -> None:
    from tests.fakes.fake_responses import PLAN_LIMIT_MESSAGE, plan_limit

    wired.fake.queue(*[plan_limit(resets_in_seconds=5400)] * 3)
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    assert events[-1][0] == "error"
    failure = events[-1][1]
    assert failure["code"] == "plan_error"
    assert "reached its usage limit" in failure["text"]
    assert "subscription_sharing_usage_limit_exceeded" in failure["text"]
    assert "You can try again after" in failure["text"] and "UTC" in failure["text"]
    assert "OpenAI API key" in failure["text"]
    # The developer-facing upstream sentence is not shown.
    assert "Ask the user" not in failure["text"]
    assert PLAN_LIMIT_MESSAGE not in failure["text"]
    assert failure["action_href"] == "/settings?tab=models#openai-key-panel"
    assert failure["action_label"] == "Add an OpenAI API key"
    assert failure["retry_at"]
    # Stored with the message, so a reload shows the same callout and link.
    with wired.db() as db:
        message = db.get(ChatMessage, failure["message_id"])
        assert message is not None and message.status == "error"
        assert message.error["action_href"] == failure["action_href"]
    # Settings > Models: the plan badge says the limit is in force, with the time.
    panel = wired.client.get("/settings/models", headers={"HX-Request": "true"})
    assert panel.status_code == 200
    assert 'data-testid="provider-limit"' in panel.text
    assert "Limit reached until" in panel.text
    assert 'data-testid="add-api-key"' in panel.text
    assert PLAN_TOKEN not in panel.text


def test_plan_usage_limit_without_a_reset_time_still_explains_and_offers_the_key(
    wired: Wired,
) -> None:
    from tests.fakes.fake_responses import plan_limit

    wired.fake.queue(*[plan_limit(kind="response.failed")] * 3)
    session_id = wired.new_session()
    events = wired.turn(session_id, {"text": "hi", "chart": SERIES})
    failure = events[-1][1]
    assert failure["code"] == "plan_error"
    assert "reached its usage limit" in failure["text"]
    assert "You can try again after" not in failure["text"]
    assert "retry_at" not in failure
    assert failure["action_label"] == "Add an OpenAI API key"
    panel = wired.client.get("/settings/models", headers={"HX-Request": "true"})
    assert "Limit reached" in panel.text and "Limit reached until" not in panel.text


def test_a_completed_answer_clears_the_plan_limit_badge(wired: Wired) -> None:
    from tests.fakes.fake_responses import plan_limit

    wired.fake.queue(plan_limit())
    session_id = wired.new_session()
    wired.turn(session_id, {"text": "hi", "chart": SERIES})
    assert wired.fake.pending == 0
    assert (
        "Limit reached" in wired.client.get("/settings/models", headers={"HX-Request": "true"}).text
    )
    wired.fake.queue(text("Plain answer."))
    events = wired.turn(session_id, {"text": "again", "chart": SERIES})
    assert events[-1][0] != "error"
    panel = wired.client.get("/settings/models", headers={"HX-Request": "true"})
    assert "Limit reached" not in panel.text and ">Ready<" in panel.text


def test_the_saved_answer_style_reaches_the_analyst(wired: Wired) -> None:
    """Acceptance fix D10: Settings > General Answer style was saved but never sent."""
    import json as _json

    from app.services.settings_service import SettingsService

    session_id = wired.new_session()
    wired.fake.queue(text("Plain answer."))
    wired.turn(session_id, {"text": "hi", "chart": SERIES})
    assert "Answer style (the user's setting)" not in _json.dumps(wired.fake.bodies()[-1])
    with wired.db() as db:
        SettingsService().set(db, "answer_style", "concise")
    wired.fake.queue(text("Short answer."))
    wired.turn(session_id, {"text": "again", "chart": SERIES})
    sent = _json.dumps(wired.fake.bodies()[-1])
    assert "Answer style (the user's setting): concise" in sent
    assert "List an item under Applied only when this answer actually does what it says" in sent
