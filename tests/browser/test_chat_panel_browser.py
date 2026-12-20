"""The Analyst chat panel in a real browser, with the chat API mocked.

Opt in with ``uv run pytest -m browser``. The chat routes are answered by
Playwright (page.route), so this checks the panel against the Phase 5 SSE
contract without a model: streaming text, the structured brief, tool rows,
blocks (a table with hostile markup and an inline chart), proposed drawings
raising the refresh event, warnings, the snapshot for a vision model, and
"Open in workspace".
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.browser.conftest import Session
from tests.browser.helpers import open_workspace

pytestmark = pytest.mark.browser

DAY = 86_400
T0 = 1_735_689_600  # 2025-01-01 00:00 UTC


def _bars(n: int = 40) -> list[dict[str, float]]:
    out = []
    for i in range(n):
        base = 100.0 + i
        out.append(
            {
                "time": T0 + i * DAY,
                "open": base,
                "high": base + 2,
                "low": base - 2,
                "close": base + 1,
                "volume": 1000,
            }
        )
    return out


BRIEF = (
    "## Facts\n- Higher highs and higher lows on D (tr_1).\n\n"
    "## Interpretation\nUptrend intact.\nConfidence: high\n\n"
    "## Drawings proposed\n- Two swing labels.\n\n## Applied\n\n"
    "## Note\nNot financial advice."
)


def _sse(events: list[tuple[str, dict[str, Any]]]) -> str:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


TABLE_FRAGMENT = (
    '<div class="chat-block-title">Swings</div>'
    '<table class="table" data-testid="swing-table"><thead><tr><th>Time</th><th>Price</th></tr>'
    '</thead><tbody><tr><td>2025-01-02</td><td class="num">101.5</td></tr></tbody></table>'
    "<script>window.__pwned = true</script>"
    '<p onclick="window.__pwned = true">note</p>'
)

CHART_FRAGMENT = (
    '<div class="chat-chart" data-chat-chart data-data-url="/api/chat/blocks/b2/data"'
    ' data-symbol="CHATOPEN" data-exchange="NSE" data-timeframe="W" data-title="CHATOPEN W"></div>'
)


def _install_routes(page: Any, captured: dict[str, Any]) -> None:
    def handle(route: Any) -> None:
        request = route.request
        url = request.url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + url.split("?", 1)[0]
        if path == "/api/chat/sessions" and request.method == "GET":
            body = {
                "sessions": [],
                "model": {"provider": "chatgpt_plan", "slug": "gpt-test", "vision": True},
            }
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        elif path == "/api/chat/sessions" and request.method == "POST":
            captured["session_csrf"] = request.headers.get("x-csrf-token")
            route.fulfill(status=201, content_type="application/json", body='{"id": "s1"}')
        elif path == "/api/chat/s1/messages":
            captured["body"] = json.loads(request.post_data or "{}")
            captured["csrf"] = request.headers.get("x-csrf-token")
            model = {"provider": "chatgpt_plan", "slug": "gpt-test", "vision": True}
            events = [
                ("start", {"message_id": 11, "model": model}),
                (
                    "tool_start",
                    {"call_id": "c1", "name": "detect_swings", "args_summary": "D, pivot 3"},
                ),
                (
                    "tool_end",
                    {
                        "call_id": "c1",
                        "name": "detect_swings",
                        "ok": True,
                        "result_id": "tr_1",
                        "summary": "8 swings",
                    },
                ),
                ("delta", {"text": BRIEF[:40]}),
                ("delta", {"text": BRIEF[40:]}),
                ("block", {"block_id": "b1", "kind": "table", "html_url": "/api/chat/blocks/b1"}),
                ("block", {"block_id": "b2", "kind": "chart", "html_url": "/api/chat/blocks/b2"}),
                (
                    "annotations",
                    {"created": ["a1", "a2"], "rejected": [{"error": "price outside the bar"}]},
                ),
                ("warning", {"code": "model_notice", "text": "A newer model is available."}),
                (
                    "done",
                    {
                        "message_id": 11,
                        "usage": {"input_tokens": 1200, "output_tokens": 300},
                        "latency_ms": 2100,
                    },
                ),
            ]
            route.fulfill(status=200, content_type="text/event-stream", body=_sse(events))
        elif path == "/api/chat/blocks/b1":
            route.fulfill(status=200, content_type="text/html", body=TABLE_FRAGMENT)
        elif path == "/api/chat/blocks/b2":
            route.fulfill(status=200, content_type="text/html", body=CHART_FRAGMENT)
        elif path == "/api/chat/blocks/b2/data":
            body = {"bars": _bars(), "timeframe": "W", "symbol": "CHATOPEN", "exchange": "NSE"}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        else:
            route.fulfill(status=404, content_type="application/json", body='{"detail": "nope"}')

    page.route("**/api/chat/**", handle)


def test_chat_turn_renders_the_contract(session: Session) -> None:
    page = session.page
    captured: dict[str, Any] = {}
    _install_routes(page, captured)
    open_workspace(page, session.server.base_url, "CHATUI")
    page.evaluate(
        """() => {
          window.__changes = [];
          document.body.addEventListener('copilot:annotations-changed',
            (e) => window.__changes.push(e.detail));
        }"""
    )
    box = page.locator("#chat-input")
    box.fill("What is the trend?")
    box.press("Shift+Enter")
    box.type("Top down please.")
    box.press("Enter")

    page.wait_for_selector(".chat-msg-assistant .chat-brief-facts")
    page.wait_for_selector("[data-testid=swing-table]")
    page.wait_for_selector(".chat-chart-canvas canvas")

    # The request: text with its newline, the chart on screen, a PNG for a vision model.
    body = captured["body"]
    assert body["text"] == "What is the trend?\nTop down please."
    assert body["chart"]["symbol"] == "CHATUI"
    assert body["chart"]["exchange"] == "NSE"
    assert body["chart"]["timeframe"] == "D"
    assert body["image"]["mime_type"] in ("image/png", "image/jpeg")
    assert len(body["image"]["data"]) > 1000
    assert captured["csrf"] and captured["csrf"] == captured["session_csrf"]

    msg = page.locator(".chat-msg-assistant").last
    assert page.locator("#chat-model-badge").inner_text() == "ChatGPT plan gpt-test"
    assert msg.locator(".chat-confidence-high").inner_text() == "Confidence: high"
    assert msg.locator(".chat-brief-applied .chat-brief-empty").count() == 1
    assert "Not financial advice." in msg.locator(".chat-advice").inner_text()
    tool = msg.locator(".chat-tool").first
    assert tool.get_attribute("data-result-id") == "tr_1"
    assert "detect_swings" in tool.inner_text()
    assert "1,200 in / 300 out tokens" in msg.locator(".chat-msg-meta").inner_text()
    # The reference chip opens its tool row.
    msg.locator(".chat-ref[data-ref=tr_1]").first.click()
    assert tool.evaluate("el => el.open") is True

    # Hostile markup in a block fragment is dropped.
    assert page.locator("#chat-log script").count() == 0
    assert page.locator("#chat-log [onclick]").count() == 0
    assert page.evaluate("() => window.__pwned === undefined")

    # Drawings: summary row and the refresh event for charts and panel.
    assert "2 drawings proposed" in msg.locator(".chat-drawings").inner_text()
    changes = page.evaluate("() => window.__changes")
    assert any(c.get("kind") == "agent" and c.get("created") == ["a1", "a2"] for c in changes)

    # Warning callout with its fix link.
    link = msg.locator(".chat-callout-warning a")
    assert link.get_attribute("href") == "/settings?tab=models"

    # Stop is hidden again and the composer is ready.
    assert page.locator("#chat-stop").is_hidden()
    assert page.locator("#chat-send").is_enabled()

    # Open in workspace loads the block's instrument into the main chart.
    msg.locator("[data-open-in-workspace]").click()
    page.wait_for_function(
        "() => document.getElementById('ws-symbol').value === 'CHATOPEN'"
        " && document.getElementById('ws-timeframe').value === 'W'"
    )
    assert "symbol=CHATOPEN" in page.url
    session.shot("chat-panel-turn")


def test_chat_shows_an_error_callout_when_the_turn_fails(session: Session) -> None:
    page = session.page
    session.console.expected.append("500")

    def handle(route: Any) -> None:
        path = "/" + route.request.url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]
        if path == "/api/chat/sessions" and route.request.method == "POST":
            route.fulfill(status=201, content_type="application/json", body='{"id": "s9"}')
        elif path == "/api/chat/sessions":
            route.fulfill(status=200, content_type="application/json", body='{"sessions": []}')
        else:
            route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail": "The model provider refused the request."}',
            )

    page.route("**/api/chat/**", handle)
    open_workspace(page, session.server.base_url, "CHATERR")
    page.fill("#chat-input", "Hello")
    page.click("#chat-send")
    callout = page.locator(".chat-callout-error")
    callout.wait_for()
    assert "refused the request" in callout.inner_text()
    assert page.locator(".chat-msg-assistant .chat-msg-state").inner_text() == "Failed"
    # Unknown model support: the image is captured and the server decides.
    assert "only if the model accepts images" in page.locator("#chat-image-note").inner_text()
