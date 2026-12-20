"""Review regressions of the chat panel in a real browser (chat API mocked).

Opt in with ``uv run pytest -m browser``. Covers: 'chart_changed' refreshing
the annotations and the pinned indicators, the server's confidence winning
over the local preview, an answer still being written after a reload, Stop
pressed before the server reported the turn, aria-busy while streaming, and
a page-load restore that resolves after a turn started.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from tests.browser.conftest import Session
from tests.browser.helpers import open_workspace

pytestmark = pytest.mark.browser

MODEL = {"provider": "chatgpt_plan", "slug": "gpt-test", "vision": False}
BRIEF = (
    "## Facts\n- Range on D (tr_1).\n\n## Interpretation\nSideways.\n"
    "Confidence: moderate\n\n## Note\nNot financial advice."
)


def _sse(events: list[tuple[str, dict[str, Any]]]) -> str:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


def _path(route: Any) -> str:
    return "/" + route.request.url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]


def _json(route: Any, body: Any, status: int = 200) -> None:
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def test_chart_changed_refreshes_annotations_and_indicators(session: Session) -> None:
    page = session.page

    def handle(route: Any) -> None:
        path = _path(route)
        if path == "/api/chat/sessions" and route.request.method == "GET":
            _json(route, {"sessions": [], "model": MODEL})
        elif path == "/api/chat/sessions":
            _json(route, {"id": "s1"}, 201)
        elif path == "/api/chat/s1/messages":
            events = [
                ("start", {"message_id": "m1", "model": MODEL}),
                ("chart_changed", {"reason": "annotations_cleared", "ids": ["a1", "a2"]}),
                ("chart_changed", {"reason": "indicator_added", "indicator_id": 7}),
                ("delta", {"text": BRIEF}),
                # The server parsed "moderate" as medium; its value is shown.
                ("done", {"message_id": "m1", "status": "complete", "confidence": "high"}),
            ]
            route.fulfill(status=200, content_type="text/event-stream", body=_sse(events))
        else:
            _json(route, {"detail": "nope"}, 404)

    page.route("**/api/chat/**", handle)
    open_workspace(page, session.server.base_url, "CHATCHG")
    page.evaluate(
        """() => {
          window.__ann = []; window.__ind = [];
          const on = (name, list) =>
            document.body.addEventListener(name, (e) => list.push(e.detail));
          on('copilot:annotations-changed', window.__ann);
          on('copilot:indicators-changed', window.__ind);
        }"""
    )
    indicator_loads: list[str] = []
    page.on(
        "request",
        lambda r: indicator_loads.append(r.url) if "/api/chart/indicators" in r.url else None,
    )
    page.fill("#chat-input", "Clear your drawings and add RSI")
    page.click("#chat-send")
    page.wait_for_selector(".chat-msg-assistant .chat-brief-interpretation")
    page.wait_for_function("() => window.__ind.length === 1")
    ann = page.evaluate("() => window.__ann")
    assert {"kind": "agent-cleared", "ids": ["a1", "a2"]} in ann
    assert page.evaluate("() => window.__ind")[0]["reason"] == "indicator_added"
    # The workspace reloaded its pinned indicators.
    deadline = time.time() + 5
    while not indicator_loads and time.time() < deadline:
        page.wait_for_timeout(100)
    assert indicator_loads, "the workspace did not reload the pinned indicators"
    msg = page.locator(".chat-msg-assistant").last
    assert msg.locator(".chat-confidence-high").inner_text() == "Confidence: high"
    assert msg.get_attribute("aria-busy") is None


def test_answer_still_being_written_after_a_reload_is_polled(session: Session) -> None:
    page = session.page
    calls = {"n": 0}

    def handle(route: Any) -> None:
        path = _path(route)
        if path == "/api/chat/sessions/s5":
            calls["n"] += 1
            status = "streaming" if calls["n"] < 2 else "complete"
            content = "" if status == "streaming" else "All done now."
            messages = [
                {"id": "u1", "role": "user", "status": "complete", "content": "Trend?"},
                {"id": "m5", "role": "assistant", "status": status, "content": content},
            ]
            _json(route, {"id": "s5", "messages": messages})
        elif path == "/api/chat/sessions":
            _json(route, {"sessions": [], "model": MODEL})
        else:
            _json(route, {"detail": "nope"}, 404)

    page.route("**/api/chat/**", handle)
    page.add_init_script("sessionStorage.setItem('copilot.chat.session', 's5')")
    open_workspace(page, session.server.base_url, "CHATPOLL")
    msg = page.locator(".chat-msg-assistant").last
    msg.locator(".chat-msg-state", has_text="Still writing...").wait_for()
    assert "(No text in this answer.)" not in msg.inner_text()
    page.wait_for_function(
        "() => [...document.querySelectorAll('.chat-msg-assistant')].some("
        "el => el.textContent.includes('All done now.'))",
        timeout=10_000,
    )
    assert calls["n"] >= 2


def test_stop_before_the_turn_started_still_tells_the_server(session: Session) -> None:
    page = session.page
    stops: list[str] = []
    held: dict[str, Any] = {}

    def handle(route: Any) -> None:
        path = _path(route)
        if path == "/api/chat/sessions" and route.request.method == "GET":
            _json(route, {"sessions": [], "model": MODEL})
        elif path == "/api/chat/sessions":
            # Hold the chat creation so Stop is pressed before anything is sent.
            held["route"] = route
        elif path == "/api/chat/s7/stop":
            stops.append(path)
            _json(route, {"stopped": True})
        elif path == "/api/chat/s7/messages":
            held["posted"] = True
            _json(route, {"detail": "should not be sent"}, 500)
        else:
            _json(route, {"detail": "nope"}, 404)

    page.route("**/api/chat/**", handle)
    open_workspace(page, session.server.base_url, "CHATSTOP")
    page.fill("#chat-input", "Hello")
    page.click("#chat-send")
    deadline = time.time() + 5
    while "route" not in held and time.time() < deadline:
        page.wait_for_timeout(50)
    page.click("#chat-stop")
    held["route"].fulfill(status=201, content_type="application/json", body='{"id": "s7"}')
    page.locator(".chat-msg-assistant .chat-msg-state", has_text="Stopped").wait_for()
    # Nothing reached the server, so there was nothing to stop there.
    assert "posted" not in held and stops == []


def test_stop_between_post_and_start_is_sent_on_start(session: Session) -> None:
    page = session.page
    stops: list[str] = []

    def handle(route: Any) -> None:
        path = _path(route)
        if path == "/api/chat/sessions" and route.request.method == "GET":
            _json(route, {"sessions": [], "model": MODEL})
        elif path == "/api/chat/sessions":
            _json(route, {"id": "s8"}, 201)
        elif path == "/api/chat/s8/stop":
            stops.append(path)
            _json(route, {"stopped": True})
        elif path == "/api/chat/s8/messages":
            # Press Stop from inside the page before 'start' is read.
            page.evaluate("() => document.getElementById('chat-stop').click()")
            events = [
                ("start", {"message_id": "m8", "model": MODEL}),
                ("delta", {"text": "Partial"}),
                ("done", {"message_id": "m8", "status": "stopped"}),
            ]
            route.fulfill(status=200, content_type="text/event-stream", body=_sse(events))
        else:
            _json(route, {"detail": "nope"}, 404)

    page.route("**/api/chat/**", handle)
    open_workspace(page, session.server.base_url, "CHATSTOP2")
    page.fill("#chat-input", "Hello")
    page.click("#chat-send")
    page.locator(".chat-msg-assistant .chat-msg-state", has_text="Stopped").wait_for()
    deadline = time.time() + 5
    while not stops and time.time() < deadline:
        page.wait_for_timeout(50)
    assert stops == ["/api/chat/s8/stop"]


def test_late_restore_does_not_clear_a_running_turn(session: Session) -> None:
    page = session.page
    held: dict[str, Any] = {}

    def handle(route: Any) -> None:
        path = _path(route)
        if path == "/api/chat/sessions/s3":
            held["restore"] = route  # answered only after the turn started
        elif path == "/api/chat/sessions":
            _json(route, {"sessions": [], "model": MODEL})
        elif path == "/api/chat/s3/messages":
            events = [
                ("start", {"message_id": "m3", "model": MODEL}),
                ("delta", {"text": "Live answer text."}),
                ("done", {"message_id": "m3", "status": "complete"}),
            ]
            route.fulfill(status=200, content_type="text/event-stream", body=_sse(events))
        else:
            _json(route, {"detail": "nope"}, 404)

    page.route("**/api/chat/**", handle)
    page.add_init_script("sessionStorage.setItem('copilot.chat.session', 's3')")
    open_workspace(page, session.server.base_url, "CHATRACE")
    deadline = time.time() + 5
    while "restore" not in held and time.time() < deadline:
        page.wait_for_timeout(50)
    page.fill("#chat-input", "Quick question")
    page.click("#chat-send")
    page.wait_for_function(
        "() => document.querySelector('#chat-log').textContent.includes('Live answer text.')"
    )
    old = {"id": "u0", "role": "user", "status": "complete", "content": "Old question"}
    held["restore"].fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({"id": "s3", "messages": [old]}),
    )
    page.wait_for_timeout(300)
    log = page.locator("#chat-log").inner_text()
    assert "Live answer text." in log and "Old question" not in log
