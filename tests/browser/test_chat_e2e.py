"""Phase 5 end to end: the Analyst chat in the Workspace, in a real browser.

The real app runs in a subprocess (tests/browser/llm_server.py: the seeded
fake OpenAlgo with swinging prices, plus made-up e2e model slugs) with
COPILOT_ENV=test, a temp data dir and random app keys. The two test-only
endpoint variables point at fakes this process runs on 127.0.0.1:

* the synthetic Sign in with ChatGPT issuer (tests/fakes/fake_siwc.py), so
  the plan is signed in through the real Settings flow;
* the fake Responses server (tests/browser/chat_fake.py), scripted to play
  the model: it reads the chart state, the top-down summary and the balance
  zones, proposes the zone with one anchor off the bar grid, corrects it
  from the hints, fetches weekly bars, renders a table over the zones and a
  chart over the bars, then streams a structured brief.

The scripted replies are functions of the request: they read the real tool
results the app sent back (zones, rejection hints, result ids), so nothing
in the script is a guessed number.

Headless Chromium then checks what a user sees: streamed text, tool rows,
the table block with the stored numbers, the inline chart, "Open in
workspace", the dashed agent zone on the main chart and in the annotation
panel, accepting it, the brief sections and the advice note, Stop in the
middle of an answer, the vision warning on a non-vision model, the sign-in
callout after signing out, and the history after a reload. No console
errors, and no token or key in any page, response, log or the raw database.

Opt in with ``uv run pytest -m browser tests/browser/test_chat_e2e.py``.
Screenshots go to COPILOT_BROWSER_SHOTS (default: a temp folder).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.browser.chat_fake import ChatFake, Slow
from tests.browser.conftest import (
    PROJECT_ROOT,
    START_TIMEOUT_S,
    _free_port,
    _kill_tree,
    _random_b64,
    confirm_modal,
    fail_on_native_dialogs,
)
from tests.browser.helpers import (
    drawings,
    layer_annotations,
    open_workspace,
    select_drawing,
    wait_chart_ready,
)
from tests.browser.llm_server import PLAN_TEXT_ONLY, PLAN_TOOLS_ONLY, PLAN_VISION
from tests.fakes.fake_responses import Reply, text, tool_call
from tests.fakes.fake_siwc import SyntheticIssuer
from tests.fixtures.fake_openalgo import FAKE_API_KEY

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")

SYMBOL = "RELIANCE"
QUESTION = "Do a top-down analysis and mark the balance zone"
ZONE_LABEL = "Balance zone"


# The scripted model: replies computed from the tool results in the request.


def tool_results(body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(tool name, parsed tool answer) for every tool output in a Responses body, in order."""
    names: dict[str, str] = {}
    found: list[tuple[str, dict[str, Any]]] = []
    for item in body.get("input") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function_call":
            names[str(item.get("call_id"))] = str(item.get("name"))
        elif item.get("type") == "function_call_output":
            try:
                parsed = json.loads(str(item.get("output")))
            except ValueError:
                parsed = {"raw": item.get("output")}
            found.append((names.get(str(item.get("call_id")), "?"), parsed))
    return found


def last_result(body: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [r for n, r in tool_results(body) if n == name]
    assert matches, f"the app sent no {name} result back to the model"
    return matches[-1]


@dataclass
class Script:
    """What the scripted model decided, for the assertions afterwards."""

    zone: dict[str, Any] | None = None
    off_grid_time: int | None = None
    corrected_time: int | None = None
    hints: dict[str, Any] | None = None
    result_ids: dict[str, str] = field(default_factory=dict)


def full_turn(fake: ChatFake, script: Script) -> None:
    def draw_off_grid(body: dict[str, Any]) -> Reply:
        zones_result = last_result(body, "detect_balance_zones")
        script.result_ids["zones"] = zones_result["result_id"]
        script.result_ids["top_down"] = last_result(body, "top_down_summary")["result_id"]
        script.result_ids["chart_state"] = last_result(body, "get_chart_state")["result_id"]
        zones = zones_result["data"]["zones"]
        assert zones, "the seeded bars produced no balance zone"
        zone = zones[-1]
        script.zone = zone
        # One hour after the zone's first bar: not a bar open time on D.
        script.off_grid_time = int(zone["start_time"]) + 3600
        return tool_call(
            "draw_annotations",
            annotations=[
                {
                    "tool": "zone",
                    "semantic": "balance",
                    "label": ZONE_LABEL,
                    "note": "Range from the balance zone tool.",
                    "points": [
                        {"time": script.off_grid_time, "price": zone["high"]},
                        {"time": zone["end_time"], "price": zone["low"]},
                    ],
                }
            ],
            evidence=[zones_result["result_id"]],
        )

    def draw_corrected(body: dict[str, Any]) -> Reply:
        answer = last_result(body, "draw_annotations")
        rejected = answer["data"]["rejected"]
        assert len(rejected) == 1 and not answer["data"]["created"], answer
        script.hints = rejected[0]["hints"]
        nearest = script.hints["nearest_bar_times"]
        script.corrected_time = int(nearest[0]["time"])
        zone = script.zone or {}
        return tool_call(
            "draw_annotations",
            annotations=[
                {
                    "tool": "zone",
                    "semantic": "balance",
                    "label": ZONE_LABEL,
                    "note": "Range from the balance zone tool.",
                    "points": [
                        {"time": script.corrected_time, "price": zone["high"]},
                        {"time": zone["end_time"], "price": zone["low"]},
                    ],
                }
            ],
            evidence=[script.result_ids["zones"]],
        )

    def table(body: dict[str, Any]) -> Reply:
        script.result_ids["ohlcv"] = last_result(body, "get_ohlcv")["result_id"]
        return tool_call(
            "render_table",
            spec={
                "title": "Balance zones",
                "result_id": script.result_ids["zones"],
                "path": "zones",
                "columns": [
                    {"key": "start_time", "label": "From", "format": "time"},
                    {"key": "high", "label": "High", "format": "price"},
                    {"key": "low", "label": "Low", "format": "price"},
                    {"key": "touches_high", "label": "Touches high", "format": "integer"},
                    {"key": "touches_low", "label": "Touches low", "format": "integer"},
                    {"key": "bars", "label": "Bars", "format": "integer"},
                ],
            },
        )

    def chart(_body: dict[str, Any]) -> Reply:
        return tool_call(
            "render_chart",
            spec={
                "title": f"{SYMBOL} weekly",
                "bars_result_id": script.result_ids["ohlcv"],
                "annotations": "none",
            },
        )

    def brief(_body: dict[str, Any]) -> Reply:
        ids = script.result_ids
        body = (
            "## Facts\n"
            f"- The chart is {SYMBOL} NSE on D [{ids['chart_state']}].\n"
            f"- The top-down stack was read timeframe by timeframe [{ids['top_down']}].\n"
            f"- The latest balance zone is in the table below [{ids['zones']}].\n"
            "## Interpretation\n"
            "Price rotates inside the marked balance zone; a close outside it would end "
            "the balance.\nConfidence: medium\n"
            "## Drawings proposed\n"
            f"- {ZONE_LABEL} on D, corrected to the nearest bar after one anchor was refused.\n"
            "## Applied\n"
            "None yet.\n"
            "## Note\n"
            "Not financial advice.\n"
        )
        return text(*[body[i : i + 24] for i in range(0, len(body), 24)])

    fake.queue(
        tool_call("get_chart_state"),
        tool_call("top_down_summary"),
        tool_call("detect_balance_zones"),
        draw_off_grid,
        draw_corrected,
        tool_call("get_ohlcv", timeframe="W", bars=120),
        table,
        chart,
    )
    # The brief streams slowly enough to see it arrive. The fake reads the
    # request only when it answers, so the slow reply is built lazily.
    fake.queue(_LazySlow(brief, delay=0.06))  # type: ignore[arg-type]


class _LazySlow(Slow):
    """A Slow reply whose body is computed from the request when it is answered."""

    def __init__(self, build: Any, delay: float) -> None:
        super().__init__(reply=Reply(), delay=delay)
        self.build = build


class ScriptedFake(ChatFake):
    """ChatFake that builds lazy slow replies from the request body."""

    def _responses(self, body: Any) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            head = self._script[0] if self._script else None
        if isinstance(head, _LazySlow) and isinstance(body, dict):
            head.reply = head.build(body)
        return super()._responses(body)


# The stack: issuer, fake model server, the app.


@dataclass
class Stack:
    base_url: str
    username: str
    password: str
    issuer: SyntheticIssuer
    fake: ScriptedFake
    data_dir: Path
    log_path: Path
    shots: Path
    seen: list[str] = field(default_factory=list)
    script: Script = field(default_factory=Script)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "data" / "copilot.db"

    def query(self, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return list(conn.execute(sql, args).fetchall())


def _listing() -> list[dict[str, Any]]:
    return [
        {"slug": PLAN_VISION, "display_name": "E2E Tools and Vision", "visibility": "list"},
        {"slug": PLAN_TOOLS_ONLY, "display_name": "E2E Tools Only", "visibility": "list"},
        {"slug": PLAN_TEXT_ONLY, "display_name": "E2E Text Only", "visibility": "list"},
    ]


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    issuer = SyntheticIssuer()
    fake = ScriptedFake(models=_listing(), tokens=issuer.access_tokens)
    port = _free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="copilot-chat-e2e-"))
    password = _random_b64(18)
    with contextlib.ExitStack() as exits:
        exits.callback(shutil.rmtree, data_dir, ignore_errors=True)
        exits.callback(issuer.close)
        api_base = exits.enter_context(fake.serve())
        env = {k: v for k, v in os.environ.items() if not k.startswith("COPILOT_")}
        env.update(
            {
                "COPILOT_ENCRYPTION_KEY": _random_b64(),
                "COPILOT_PEPPER": _random_b64(),
                "COPILOT_SALT": _random_b64(),
                "COPILOT_HOST": "127.0.0.1",
                "COPILOT_PORT": str(port),
                "COPILOT_DATA_DIR": str(data_dir / "data"),
                "COPILOT_LOG_LEVEL": "INFO",
                "COPILOT_BROWSER_ADMIN_USER": "admin",
                "COPILOT_BROWSER_ADMIN_PASSWORD": password,
                "COPILOT_ENV": "test",
                "COPILOT_TEST_SIWC_ISSUER": issuer.origin,
                "COPILOT_TEST_OPENAI_API_BASE": api_base,
            }
        )
        log_path = data_dir / "server.log"
        log = exits.enter_context(log_path.open("wb"))
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.browser.llm_server"],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        exits.callback(_kill_tree, proc)
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                log.flush()
                raise RuntimeError("chat e2e server exited:\n" + log_path.read_text("utf-8"))
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(base_url + "/login", timeout=2).status_code == 200:
                    break
            if time.monotonic() > deadline:
                raise RuntimeError("chat e2e server did not start in time")
            time.sleep(0.3)
        shots = Path(
            os.environ.get("COPILOT_BROWSER_SHOTS")
            or Path(tempfile.gettempdir()) / "trading-copilot-browser-shots"
        )
        shots.mkdir(parents=True, exist_ok=True)
        yield Stack(
            base_url=base_url,
            username="admin",
            password=password,
            issuer=issuer,
            fake=fake,
            data_dir=data_dir,
            log_path=log_path,
            shots=shots,
        )


@dataclass
class UI:
    page: Any
    context: Any
    stack: Stack
    responses: list[Any] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def capture(self) -> None:
        self.stack.seen.append(self.page.content())
        pending, self.responses = self.responses, []
        for response in pending:
            with contextlib.suppress(Exception):
                self.stack.seen.append(response.text())

    def shot(self, name: str) -> None:
        self.page.screenshot(path=str(self.stack.shots / f"chat-{name}.png"))

    def goto(self, path: str) -> None:
        self.page.goto(self.stack.base_url + path)
        self.capture()


@pytest.fixture
def ui(stack: Stack, chromium: Any) -> Iterator[UI]:
    context = chromium.new_context(viewport={"width": 1600, "height": 1100})
    page = context.new_page()
    page.set_default_timeout(20_000)
    view = UI(page=page, context=context, stack=stack)
    # Confirmations use the in-page modal; a native dialog fails the test.
    fail_on_native_dialogs(page, view.errors)
    page.on("console", lambda m: view.errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: view.errors.append(f"pageerror: {e}"))
    context.on(
        "response",
        lambda r: view.responses.append(r) if r.url.startswith(stack.base_url) else None,
    )
    page.goto(stack.base_url + "/login")
    page.fill("input[name=username]", stack.username)
    page.fill("input[name=password]", stack.password)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "/login" not in url)
    try:
        yield view
        view.capture()
        assert view.errors == [], "\n".join(view.errors)
    finally:
        context.close()


# Steps.


def sign_in(ui: UI) -> None:
    ui.goto("/settings?tab=secrets")
    if ui.page.locator("#chatgpt-panel .badge-success").count():
        return
    with ui.context.expect_page() as popup_info:
        ui.page.locator("[data-chatgpt-signin]").first.click()
    popup = popup_info.value
    popup.wait_for_url(re.compile(r"^http://127\.0\.0\.1:\d+/auth/callback\?"))
    popup.wait_for_load_state()
    ui.stack.seen.append(popup.content())
    popup.close()
    ui.page.wait_for_selector("#chatgpt-panel .badge-success")
    ui.capture()


def sign_out(ui: UI) -> None:
    ui.goto("/settings?tab=secrets")
    if ui.page.locator("#chatgpt-panel .badge-success").count() == 0:
        return
    ui.page.get_by_role("button", name="Sign out", exact=True).click()
    confirm_modal(ui.page, "Sign out")
    ui.page.wait_for_selector("#chatgpt-panel [data-chatgpt-signin]")
    ui.capture()


def refresh_models(ui: UI) -> None:
    ui.goto("/settings?tab=models")
    ui.page.get_by_role("button", name="Refresh models").click()
    ui.page.wait_for_function(
        "() => [...document.querySelectorAll('.alert-success, .alert-error, .alert-warning')]"
        ".some(e => /refresh/i.test(e.textContent))"
    )
    ui.page.wait_for_load_state("networkidle")
    ui.capture()


def set_analyst_model(ui: UI, slug: str) -> None:
    """Pick the Analyst's model on Settings > Models ("" is the default)."""
    ui.goto("/settings?tab=models")
    form = ui.page.locator("form:has(#override-analyst)")
    form.locator("select").select_option(slug)
    form.get_by_role("button", name="Save").click()
    ui.page.wait_for_load_state("networkidle")
    ui.goto("/settings?tab=models")
    assert ui.page.locator("#override-analyst").input_value() == slug
    ui.capture()


def open_chart(ui: UI, tf: str = "D") -> None:
    open_workspace(ui.page, ui.stack.base_url, SYMBOL, tf)
    ui.page.wait_for_selector("#chat-input")
    ui.capture()


def send(ui: UI, message: str) -> Any:
    before = ui.page.locator(".chat-msg-assistant").count()
    ui.page.fill("#chat-input", message)
    ui.page.press("#chat-input", "Enter")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
    )
    return ui.page.locator(".chat-msg-assistant").last


def wait_finished(ui: UI, timeout: float = 30_000) -> None:
    ui.page.wait_for_function(
        "() => document.getElementById('chat-stop').hidden"
        " && !document.getElementById('chat-send').disabled",
        timeout=timeout,
    )


def assistant_rows(stack: Stack) -> list[tuple[Any, ...]]:
    return stack.query(
        "SELECT id, status, content, tool_calls, annotations, warnings, error, model_slug,"
        " chart_state_version, usage, latency_ms, run_id FROM chat_messages"
        " WHERE role = 'assistant' ORDER BY created_at"
    )


# The tests, in the order a user would go.


def test_full_analysis_turn(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    refresh_models(ui)
    full_turn(stack.fake, stack.script)
    open_chart(ui)
    msg = send(ui, QUESTION)

    # Text streams in: part of the brief is on screen while the turn still runs.
    page.wait_for_function(
        "() => { const m = [...document.querySelectorAll('.chat-msg-assistant')].pop();"
        " const t = m.querySelector('[data-slot=body]').textContent;"
        " return t.includes('Facts') && !document.getElementById('chat-stop').hidden; }"
    )
    ui.shot("01-streaming")
    wait_finished(ui)
    page.wait_for_selector(".chat-msg-assistant .chat-block-table table")
    page.wait_for_selector(".chat-msg-assistant .chat-chart canvas")
    ui.capture()

    # Tool rows, in the order the model called them, all successful.
    tools = msg.locator(".chat-tool")
    names = [tools.nth(i).locator(".chat-tool-name").inner_text() for i in range(tools.count())]
    assert names == [
        "get_chart_state",
        "top_down_summary",
        "detect_balance_zones",
        "draw_annotations",
        "draw_annotations",
        "get_ohlcv",
        "render_table",
        "render_chart",
    ], names
    states = [tools.nth(i).locator(".chat-tool-state").text_content() for i in range(tools.count())]
    assert states == ["done"] * len(names), states
    assert tools.nth(2).get_attribute("data-result-id") == stack.script.result_ids["zones"]

    # The off-grid anchor came back with hints and the retry used them.
    script = stack.script
    assert script.hints is not None and script.corrected_time is not None
    assert script.corrected_time != script.off_grid_time
    assert script.corrected_time == int(script.zone["start_time"])  # type: ignore[index]
    drawings_text = msg.locator(".chat-drawings").inner_text()
    assert "1 refused" in drawings_text and "1 drawing proposed" in drawings_text

    # Brief sections, confidence chip, empty Applied list and the advice note.
    for key in ("facts", "interpretation", "drawings", "applied", "note"):
        assert msg.locator(f".chat-brief-{key}").count() == 1, key
    assert msg.locator(".chat-confidence-medium").count() == 1
    assert "Not financial advice" in msg.locator(".chat-advice").inner_text()
    assert msg.locator(f".chat-ref[data-ref={script.result_ids['zones']}]").count() >= 1

    # The table shows exactly the stored tool result.
    (message_id, status, *_rest) = assistant_rows(stack)[-1]
    assert status == "complete"
    (raw,) = stack.query(
        "SELECT data FROM chat_tool_results WHERE message_id = ? AND result_id = ?",
        message_id,
        script.result_ids["zones"],
    )[0]
    zones = json.loads(raw)["zones"]
    rows = msg.locator(".chat-block-table tbody tr")
    assert rows.count() == len(zones)
    for i, zone in enumerate(zones):
        cells = rows.nth(i).locator("td").all_inner_texts()
        assert cells[1] == f"{zone['high']:,.2f}", (cells, zone)
        assert cells[2] == f"{zone['low']:,.2f}", (cells, zone)
        assert cells[3:] == [
            f"{zone['touches_high']:,}",
            f"{zone['touches_low']:,}",
            f"{zone['bars']:,}",
        ], (cells, zone)
    ui.shot("02-answer")
    # Close-ups of the brief and the two blocks (the side column scrolls).
    msg.locator("[data-slot=body]").screenshot(path=str(stack.shots / "chat-02a-brief.png"))
    msg.locator(".chat-blocks").screenshot(path=str(stack.shots / "chat-02b-blocks.png"))

    # The trace: model, tools with result ids, annotations, state version, usage.
    row = assistant_rows(stack)[-1]
    tool_calls = json.loads(row[3])
    assert [c["result_id"] for c in tool_calls] == [f"tr_{n}" for n in range(1, 9)]
    annotations = json.loads(row[4])
    assert len(annotations["created"]) == 1 and len(annotations["rejected"]) == 1
    assert row[7] == PLAN_VISION and row[8] is not None and row[10] is not None
    assert json.loads(row[9])["total_tokens"] > 0
    uses = stack.query(
        "SELECT provider, slug FROM model_uses WHERE output_kind = 'chat_message'"
        " AND output_id = ?",
        message_id,
    )
    assert uses == [("chatgpt_plan", PLAN_VISION)]
    (zone_id,) = annotations["created"]
    author, ann_status, source = stack.query(
        "SELECT author, status, source FROM annotations WHERE id = ?", zone_id
    )[0]
    assert (author, ann_status) == ("agent", "proposed")
    source = json.loads(source)
    assert source == {
        "model": f"chatgpt_plan/{PLAN_VISION}",
        "run_id": row[11],
        "evidence": [script.result_ids["zones"]],
    }

    # The agent zone is on the main chart, dashed, and listed in the panel.
    page.wait_for_function(
        "(id) => Boolean(document.querySelector('[data-testid=ws-chart]')"
        ".copilotView.layer.draw.get(id))",
        arg=zone_id,
    )
    zone_drawing = next(d for d in drawings(page) if d["id"] == zone_id)
    assert zone_drawing["tool"] == "rectangle"
    assert zone_drawing["style"]["lineStyle"] == "dashed", zone_drawing["style"]
    item = page.locator(f"[data-testid=annotation-item][data-annotation-id='{zone_id}']")
    item.wait_for()
    assert item.get_attribute("data-status") == "proposed"
    assert "AI" in item.inner_text()
    ui.shot("03-zone-proposed")

    # Accept it from its popover.
    zone_ann = next(a for a in layer_annotations(page) if a["id"] == zone_id)
    pop = select_drawing(page, zone_ann)
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"{zone_id}/accept")) as info:
        pop.get_by_role("button", name="Accept").click()
    assert info.value.status == 200
    page.wait_for_function(
        """(id) => document.querySelector(`[data-annotation-id='${id}']`)
             ?.getAttribute('data-status') === 'accepted'""",
        arg=zone_id,
    )
    accepted = next(d for d in drawings(page) if d["id"] == zone_id)
    assert accepted["style"]["lineStyle"] == "solid"
    page.keyboard.press("Escape")
    ui.shot("04-zone-accepted")

    # Open in workspace: the chart block's weekly chart goes to the main chart.
    buttons = msg.locator(".chat-block-chart [data-open-in-workspace]")
    assert buttons.count() == 1  # one action per chart, never two
    buttons.first.click()
    page.wait_for_function(
        "() => document.getElementById('ws-symbol').value === 'RELIANCE'"
        " && document.getElementById('ws-timeframe').value === 'W'"
    )
    wait_chart_ready(page, 0, "W")
    ui.shot("05-open-in-workspace")

    # Reload: the chat comes back with its tools, blocks and brief.
    page.reload()
    wait_chart_ready(page, 0)
    page.wait_for_selector(".chat-msg-assistant .chat-block-table table")
    page.wait_for_selector(".chat-msg-assistant .chat-chart canvas")
    restored = page.locator(".chat-msg-assistant").last
    assert restored.locator(".chat-tool").count() == 8
    assert restored.locator(".chat-brief-facts").count() == 1
    assert restored.locator(".chat-block-table tbody tr").count() == len(zones)
    assert page.locator(".chat-msg-user").last.inner_text().endswith(QUESTION)
    ui.shot("06-history-after-reload")


def test_stop_in_the_middle_of_an_answer(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    words = [f"word{i} " for i in range(200)]
    stack.fake.queue(Slow(text(*words), delay=0.15))  # type: ignore[arg-type]
    open_chart(ui)
    page.click("#chat-new")
    msg = send(ui, "Explain the structure slowly.")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.chat-msg-assistant')].pop()"
        ".querySelector('[data-slot=body]').textContent.includes('word3')"
    )
    page.click("#chat-stop")
    wait_finished(ui, timeout=15_000)
    assert msg.locator(".chat-msg-state").text_content() == "Stopped"
    shown = msg.locator("[data-slot=body]").inner_text()
    assert "word3" in shown and "word199" not in shown
    status = assistant_rows(stack)[-1][1]
    assert status == "stopped"
    ui.shot("07-stopped")


def test_non_vision_model_shows_the_vision_warning(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    set_analyst_model(ui, PLAN_TOOLS_ONLY)
    try:
        stack.fake.queue(text("I read the chart state and the bar summaries only."))
        before = len(stack.fake.bodies())
        open_chart(ui)
        page.click("#chat-new")
        assert page.is_checked("#chat-image")
        msg = send(ui, "What do you see on the chart?")
        wait_finished(ui)
        callout = msg.locator(".chat-callout-warning[data-code=no_vision]")
        callout.wait_for()
        assert "The image was not sent" in callout.inner_text()
        assert PLAN_VISION in callout.inner_text()  # the switch it offers
        assert callout.locator("a").get_attribute("href") == "/settings?tab=models"
        assert "Choose a vision model" in page.inner_text("#chat-image-note")
        # No image went to the model.
        from tests.fakes.fake_responses import input_images

        assert all(not input_images(b) for b in stack.fake.bodies()[before:])
        warnings = json.loads(assistant_rows(stack)[-1][5])
        assert warnings and warnings[0]["code"] == "no_vision"
        ui.shot("08-no-vision-warning")
    finally:
        set_analyst_model(ui, "")


def test_signed_out_shows_the_sign_in_callout(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_out(ui)
    before = len(stack.fake.bodies())
    open_chart(ui)
    page.click("#chat-new")
    msg = send(ui, "Is the trend up?")
    wait_finished(ui)
    callout = msg.locator(".chat-callout-error")
    callout.wait_for()
    assert "Not signed in" in callout.inner_text()
    link = callout.locator("a")
    assert link.inner_text() == "Sign in"
    # Sign in with ChatGPT lives on the Secrets tab (the Models tab has no
    # sign-in control).
    assert link.get_attribute("href") == "/settings?tab=secrets"
    assert msg.locator(".chat-msg-state").text_content() == "Failed"
    assert len(stack.fake.bodies()) == before  # nothing was sent to a model
    error = json.loads(assistant_rows(stack)[-1][6])
    assert error["code"] == "not_signed_in"
    ui.shot("09-signed-out")


def test_no_secret_in_any_page_response_log_or_raw_database(stack: Stack) -> None:
    issuer = stack.issuer
    with issuer.lock:
        minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    for form in issuer.token_posts("authorization_code"):
        minted.update({form["code"], form["code_verifier"]})
    assert len(minted) > 3
    pages = "\n".join(stack.seen)
    assert "Balance zones" in pages  # the capture really saw the chat
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")
    assert "/api/chat/" in logs
    raw_db = b"".join(p.read_bytes() for p in stack.db_path.parent.glob("*.db*"))
    for value in minted:
        assert value not in pages, "a token reached a page"
        assert value not in logs, "a token reached the server log"
        assert value.encode() not in raw_db, "a token is stored unencrypted"
    # The (fake) OpenAlgo key is stored sealed and never shown.
    assert FAKE_API_KEY not in pages and FAKE_API_KEY not in logs
    assert FAKE_API_KEY.encode() not in raw_db
    # Bearers never reached the model context either.
    bodies = json.dumps(stack.fake.bodies())
    for value in minted:
        assert value not in bodies, "a token reached the model's input"
