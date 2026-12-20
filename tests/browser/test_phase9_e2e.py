"""Phase 9 end to end: personas, the Research agent, settings, confirmations, Stop, the dashboard.

The same stack as the Phase 5 to 8 tests (tests/browser/test_chat_e2e.py):
the real app in a subprocess with the seeded fake OpenAlgo, the synthetic
Sign in with ChatGPT issuer and the fake Responses server, all on 127.0.0.1.

Covered, in the order a user would go:

(a) personas: create "Positional investor" on the Personas page (a never
    rule, concise length), scope one best practice to the default persona,
    pick the new persona in the Workspace chat. The fake Analyst's request
    has the fenced persona section with the safety precedence after it, the
    unscoped best practice and not the one scoped to the other persona; the
    answer records the persona.
(b) research: "compare RELIANCE, TCS and INFY relative strength on D" goes to
    the Research agent (its own instructions and tool list), the server
    computes the comparison and the table block in the chat shows the stored
    rows.
(c) settings: a drawing (anchor) tolerance, the replay tolerance and an
    analysis preference are saved; one panel is reset to the defaults.
(d) every destructive action tried here asks in the in-page modal: Cancel
    and Esc leave everything as it was, Confirm does it (delete a lesson,
    delete a memory, roll back a skill, delete a persona, clear agent
    drawings, delete the OpenAlgo key).
(e) Stop on the Learning page ends the server's Reflection run.
(f) the Learning dashboard on seeded history (an old week no other step
    touches): tiles, trend tables and the per-model comparison show the
    seeded numbers exactly, the filters narrow them, an empty range shows the
    empty state.
(g) no console errors, no native dialog (the shared browser guard), and no
    token or key in any page, response or log.

Opt in with ``uv run pytest -m browser tests/browser/test_phase9_e2e.py``;
screenshots go to COPILOT_BROWSER_SHOTS (default: a temp folder), named
phase9-*.png.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session as OrmSession

from tests.browser.chat_fake import Slow
from tests.browser.conftest import cancel_modal, confirm_modal, fail_on_native_dialogs
from tests.browser.helpers import api, run_demo, server_annotations
from tests.browser.test_chat_e2e import (
    SYMBOL,
    Stack,
    last_result,
    open_chart,
    refresh_models,
    sign_in,
    wait_finished,
)
from tests.browser.test_chat_e2e import stack as stack
from tests.fakes.fake_responses import Reply, text
from tests.fixtures.fake_openalgo import FAKE_API_KEY

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")

DEFAULT_PERSONA = "persona-default"
INVESTOR = "Positional investor"
INVESTOR_ROLE = "Positional investor in NSE large caps"
NEVER_RULE = "Suggest intraday trades or scalps"
SHARED_BP = "Shared trend practice"
SHARED_RULE = "Read the weekly trend before the daily chart."
SCOPED_BP = "Default persona only practice"
SCOPED_RULE = "Mention the opening range on every daily chart."
MEMORY_TEXT = "The user reviews charts after the close only."
QUESTION = "What is the trend on this chart?"
RESEARCH_QUESTION = "compare RELIANCE, TCS and INFY relative strength on D"
RESEARCH_SYMBOLS = ["RELIANCE", "TCS", "INFY"]
SKILL_NAME = "phase9-rollback-skill"
MODAL = "dialog#app-modal"


# The browser.


@dataclass
class UI:
    page: Any
    context: Any
    stack: Stack
    responses: list[Any] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    expected: list[str] = field(default_factory=list)

    def capture(self) -> None:
        self.stack.seen.append(self.page.content())
        pending, self.responses = self.responses, []
        for response in pending:
            with contextlib.suppress(Exception):
                if "image/" not in (response.headers.get("content-type") or ""):
                    self.stack.seen.append(response.text())

    def shot(self, name: str) -> None:
        self.page.screenshot(path=str(self.stack.shots / f"phase9-{name}.png"), full_page=True)

    def goto(self, path: str) -> None:
        self.page.goto(self.stack.base_url + path)
        self.capture()

    def unexpected(self) -> list[str]:
        return [e for e in self.errors if not any(x in e for x in self.expected)]


@pytest.fixture
def ui(stack: Stack, chromium: Any) -> Iterator[UI]:
    context = chromium.new_context(viewport={"width": 1600, "height": 1100})
    page = context.new_page()
    page.set_default_timeout(20_000)
    view = UI(page=page, context=context, stack=stack)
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
        assert view.unexpected() == [], "\n".join(view.unexpected())
    finally:
        context.close()


def send(ui: UI, message: str) -> Any:
    before = ui.page.locator(".chat-msg-assistant").count()
    ui.page.fill("#chat-input", message)
    ui.page.press("#chat-input", "Enter")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
    )
    return ui.page.locator(".chat-msg-assistant").last


def requests_to(page: Any, suffix: str) -> list[str]:
    seen: list[str] = []
    page.on(
        "request",
        lambda r: seen.append(r.url) if r.url.split("?")[0].endswith(suffix) else None,
    )
    return seen


def esc_then_cancel(page: Any, opener: Any, title: str) -> None:
    """Open the modal twice: Esc closes it, then Cancel does; neither may act."""
    opener.click()
    modal = page.locator(f"{MODAL}[open]")
    modal.wait_for()
    assert title in modal.locator("#app-modal-title").inner_text()
    page.keyboard.press("Escape")
    page.wait_for_selector(f"{MODAL}[open]", state="detached")
    opener.click()
    cancel_modal(page)
    page.wait_for_timeout(300)


# Reading what reached the model.


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def chunk_with(body: dict[str, Any], needle: str) -> str:
    for chunk in _strings(body):
        if needle in chunk:
            return chunk
    return ""


def applied_block(body: dict[str, Any]) -> str:
    """The fenced "Applied knowledge" section of an Analyst request, or ""."""
    for chunk in _strings(body):
        found = re.search(
            r"## Applied knowledge \(approved by the user\).*?```text\n(.*?)\n```", chunk, re.S
        )
        if found:
            return found.group(1)
    return ""


def tool_names(body: dict[str, Any]) -> set[str]:
    return {str(t.get("name")) for t in body.get("tools") or [] if isinstance(t, dict)}


def _call(tool: str, /, **arguments: Any) -> Reply:
    return Reply(function_calls=[(tool, arguments)])


def brief_text(fact: str, interpretation: str) -> Reply:
    answer = (
        "## Facts\n"
        f"- {fact}\n"
        "## Interpretation\n"
        f"{interpretation}\nConfidence: medium\n"
        "## Drawings proposed\n"
        "None.\n"
        "## Applied\n"
        "None.\n"
        "## Note\n"
        "Not financial advice.\n"
    )
    return text(*[answer[i : i + 40] for i in range(0, len(answer), 40)])


# Seeding straight into the app database (the test process, not the server).


def _engine(stack: Stack) -> Any:
    return create_engine(f"sqlite:///{stack.db_path}")


def admin_id(stack: Stack) -> int:
    return int(stack.query("SELECT id FROM users WHERE username = 'admin'")[0][0])


def seed_best_practices(stack: Stack) -> dict[str, str]:
    from app.services.learning import best_practices

    engine = _engine(stack)
    try:
        with OrmSession(engine) as db:
            shared = best_practices.create(
                db,
                title=SHARED_BP,
                body="Trend first, from the top down.",
                rules=[SHARED_RULE],
                scope={},
                evidence=None,
            )
            scoped = best_practices.create(
                db,
                title=SCOPED_BP,
                body="Only for the default persona.",
                rules=[SCOPED_RULE],
                scope={},
                evidence=None,
            )
            return {"shared": shared.id, "scoped": scoped.id}
    finally:
        engine.dispose()


def seed_lesson(stack: Stack) -> str:
    from tests.fixtures.reflection_fixtures import make_lesson

    engine = _engine(stack)
    try:
        with OrmSession(engine) as db:
            return make_lesson(
                db, admin_id(stack), title="Phase 9 lesson to delete", explanation="Scratch."
            )
    finally:
        engine.dispose()


def seed_memory(stack: Stack) -> str:
    from app.services.learning.memory_store import add_memory, memory_store_for

    engine = _engine(stack)
    try:
        with OrmSession(engine) as db:
            record = add_memory(db, memory_store_for(stack.data_dir / "data"), MEMORY_TEXT)
            return str(record["id"])
    finally:
        engine.dispose()


def seed_two_version_skill(stack: Stack) -> str:
    """A skill whose v1 and then v2 were approved (v2 current), so v1 can be rolled back to."""
    from app.services.skills import service
    from tests.fixtures.skill_core_fakes import finish_run, spec

    # Monthly triggers: no analysis in this module asks for M, so the skill
    # never changes what the Analyst is told in the other steps.
    triggers = {"timeframes": ["M"], "task_tags": ["balance_zone"]}
    engine = _engine(stack)
    try:
        with OrmSession(engine) as db:
            v1 = service.create_draft(
                db, spec(name=SKILL_NAME, triggers=triggers), user_id=admin_id(stack)
            )
            finish_run(db, v1)
            service.approve(db, v1.skill_id, v1.version)
            v2 = service.new_version(
                db,
                v1.skill_id,
                spec(
                    name=SKILL_NAME,
                    triggers=triggers,
                    tool_params={"balance_min_touches": 4, "balance_min_bars": 6},
                ),
                user_id=admin_id(stack),
            )
            finish_run(db, v2)
            service.approve(db, v2.skill_id, v2.version)
            return str(v1.skill_id)
    finally:
        engine.dispose()


# Shared between the tests of this module (they run in file order).
STATE: dict[str, Any] = {}


def test_a_persona_shapes_the_analyst_and_scoping_holds(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    refresh_models(ui)
    STATE["bps"] = seed_best_practices(stack)

    # Create the persona on the Personas page.
    ui.goto("/personas?edit=new")
    page.fill("[data-testid=persona-name]", INVESTOR)
    page.fill("[data-testid=persona-role]", INVESTOR_ROLE)
    page.select_option("[data-testid=persona-verbosity]", "concise")
    page.select_option("[data-testid=persona-risk_stance]", "conservative")
    page.fill("[data-testid=persona-never]", NEVER_RULE)
    page.click("[data-testid=persona-save]")
    page.wait_for_selector(f"text=Persona '{INVESTOR}' created.")
    preview = page.locator("[data-testid=persona-preview] pre").inner_text()
    assert f"Never: {NEVER_RULE}" in preview and "Length: concise" in preview
    investor = stack.query("SELECT id FROM personas WHERE name = ?", INVESTOR)[0][0]
    STATE["investor"] = investor
    ui.shot("01-persona-created")

    # Scope one best practice to the default persona.
    ui.goto(f"/personas?edit={DEFAULT_PERSONA}")
    page.select_option(
        "[data-testid=persona-scope-select]", f"best_practice:{STATE['bps']['scoped']}"
    )
    page.click("[data-testid=persona-scope-add]")
    page.wait_for_selector(f"[data-testid=persona-scoped-item]:has-text('{SCOPED_BP}')")
    assert stack.query(
        "SELECT persona_scope FROM best_practices WHERE id = ?", STATE["bps"]["scoped"]
    ) == [(DEFAULT_PERSONA,)]
    ui.shot("02-persona-scope")

    # Pick the persona in a new Workspace chat.
    open_chart(ui)
    page.click("#chat-new")
    page.wait_for_function(
        "(name) => [...document.querySelectorAll('#chat-persona option')]"
        ".some(o => o.textContent === name)",
        arg=INVESTOR,
    )
    assert "(default)" in page.locator("#chat-persona option:checked").inner_text()
    with page.expect_response(lambda r: r.url.endswith("/persona") and r.request.method == "PUT"):
        page.select_option("#chat-persona", label=INVESTOR)
    session_id = stack.query(
        "SELECT id FROM chat_sessions WHERE persona_id = ? ORDER BY created_at DESC", investor
    )[0][0]
    STATE["session"] = session_id

    seen: dict[str, Any] = {}

    def look(body: dict[str, Any]) -> Reply:
        seen["body"] = body
        return _call("get_chart_state")

    def brief(body: dict[str, Any]) -> Reply:
        result = last_result(body, "get_chart_state")["result_id"]
        return brief_text(
            f"The chart is {SYMBOL} NSE on D [{result}].",
            "The weekly trend leads; a positional view waits for a daily close.",
        )

    stack.fake.queue(look, brief)  # type: ignore[arg-type]
    msg = send(ui, QUESTION)
    wait_finished(ui)
    ui.capture()
    assert "Not financial advice" in msg.locator(".chat-advice").inner_text()
    ui.shot("03-analysis-with-persona")

    # The persona reached the Analyst fenced, and the safety text follows it.
    from app.services.personas.render import HEADING, SAFETY_PRECEDENCE

    body = seen["body"]
    chunk = chunk_with(body, HEADING)
    assert chunk, "no persona section reached the Analyst"
    fenced = re.search(re.escape(HEADING) + r".*?```text\n(.*?)\n```", chunk, re.S)
    assert fenced, "the persona section is not fenced"
    persona_text = fenced.group(1)
    assert f"Name: {INVESTOR}" in persona_text and f"Never: {NEVER_RULE}" in persona_text
    assert "Length: concise" in persona_text
    assert SAFETY_PRECEDENCE in chunk
    assert chunk.index(SAFETY_PRECEDENCE) > chunk.index(fenced.group(0))
    # The built-in rules come before the persona.
    assert chunk.lower().index("never place, modify or cancel orders") < chunk.index(HEADING)

    # The unscoped best practice applies, the one scoped to the default persona does not.
    block = applied_block(body)
    assert SHARED_RULE in block, block
    assert SCOPED_RULE not in block and SCOPED_BP not in block

    # The answer records its persona, its agent and what was applied.
    persona_id, agent, applied, trace = stack.query(
        "SELECT persona_id, agent, applied, context_trace FROM chat_messages"
        " WHERE role = 'assistant' AND session_id = ? ORDER BY created_at DESC",
        session_id,
    )[0]
    assert persona_id == investor and agent == "analyst"
    practices = [p["id"] for p in json.loads(applied)["best_practices"]]
    assert practices == [STATE["bps"]["shared"]]
    assert json.loads(trace)["persona"]["id"] == investor

    # Reopening the chat shows its persona.
    page.reload()
    page.wait_for_function(
        "(name) => document.querySelector('#chat-persona option:checked')?.textContent === name",
        arg=INVESTOR,
    )


def test_b_research_question_goes_to_the_research_agent(ui: UI, stack: Stack) -> None:
    page = ui.page
    from app.agents import research
    from app.agents.tools import research_tools
    from app.services.personas.render import HEADING, SAFETY_PRECEDENCE

    seen: dict[str, Any] = {}

    def compare(body: dict[str, Any]) -> Reply:
        seen["first"] = body
        return _call("compare_symbols", symbols=RESEARCH_SYMBOLS, timeframe="D", bars=20)

    def table(body: dict[str, Any]) -> Reply:
        result = last_result(body, "compare_symbols")
        seen["compare"] = result
        return _call(
            "render_table",
            spec={
                "title": "Relative strength over 20 D bars",
                "result_id": result["result_id"],
                "path": "rows",
                "columns": [
                    {"key": "rank", "label": "Rank", "format": "integer"},
                    {"key": "symbol", "label": "Symbol"},
                    {"key": "change_pct", "label": "Change %", "format": "number"},
                    {"key": "last_close", "label": "Last close", "format": "price"},
                ],
            },
        )

    def brief(body: dict[str, Any]) -> Reply:
        result = seen["compare"]["result_id"]
        return brief_text(
            f"Three symbols were ranked over 20 D bars [{result}].",
            "The ranking compares change over the same window.",
        )

    stack.fake.queue(compare, table, brief)  # type: ignore[arg-type]
    open_chart(ui)
    page.wait_for_function(
        "(name) => [...document.querySelectorAll('#chat-persona option')]"
        ".some(o => o.textContent === name)",
        arg=INVESTOR,
    )
    # A fresh browser may open another chat: point the one on screen at the investor.
    if page.locator("#chat-persona option:checked").inner_text() != INVESTOR:
        with page.expect_response(
            lambda r: r.url.endswith("/persona") and r.request.method == "PUT"
        ):
            page.select_option("#chat-persona", label=INVESTOR)
    msg = send(ui, RESEARCH_QUESTION)
    wait_finished(ui)
    page.wait_for_selector(".chat-msg-assistant .chat-block-table table")
    ui.capture()

    # The Research agent answered: its instructions and only its tools.
    first = seen["first"]
    assert chunk_with(first, research.ROLE_TEXT[:80]), "not the research instructions"
    assert tool_names(first) == set(research_tools.tool_names())
    assert not {"draw_annotations", "set_chart"} & tool_names(first)
    # The chat's persona shapes it as well, with the safety text after it.
    chunk = chunk_with(first, HEADING)
    assert INVESTOR in chunk and chunk.index(SAFETY_PRECEDENCE) > chunk.index(HEADING)

    # The table shows the server's comparison, row for row.
    message_id, agent, persona_id, trace, model = stack.query(
        "SELECT id, agent, persona_id, context_trace, model_slug FROM chat_messages"
        " WHERE role = 'assistant' ORDER BY created_at DESC"
    )[0]
    assert agent == "research" and persona_id == STATE["investor"] and model
    assert json.loads(trace)["route"] == "research"
    (raw,) = stack.query(
        "SELECT data FROM chat_tool_results WHERE message_id = ? AND tool = 'compare_symbols'",
        message_id,
    )[0]
    rows = json.loads(raw)["rows"]
    assert {r["symbol"] for r in rows} == set(RESEARCH_SYMBOLS)
    cells = msg.locator(".chat-block-table tbody tr")
    assert cells.count() == 3
    for i, row in enumerate(rows):
        texts = cells.nth(i).locator("td").all_inner_texts()
        assert texts[0] == str(row["rank"]) and texts[1] == row["symbol"], (texts, row)
    names = msg.locator(".chat-tool .chat-tool-name").all_inner_texts()
    assert names == ["compare_symbols", "render_table"], names
    # The header names the agent, live and after a reload (review fix).
    assert msg.locator("[data-slot=role]").inner_text().strip().lower() == "research"
    assert msg.get_attribute("data-agent") == "research"
    page.reload()
    page.wait_for_selector(".chat-msg-assistant .chat-block-table table")
    stored = page.locator(f".chat-msg-assistant[data-message-id='{message_id}']")
    assert stored.locator("[data-slot=role]").inner_text().strip().lower() == "research"
    msg = stored
    msg.locator(".chat-blocks").screenshot(path=str(stack.shots / "phase9-04a-research-table.png"))
    ui.shot("04-research-answer")


def test_c_settings_save_and_reset(ui: UI, stack: Stack) -> None:
    page = ui.page

    # A drawing anchor tolerance (Chart review, General tab).
    ui.goto("/settings")
    page.fill("#chart-price_tolerance_pct", "0.35")
    page.click("#chart-panel button[type=submit]:has-text('Save chart settings')")
    page.wait_for_selector("text=Chart settings saved.")

    # The replay tolerance and an analysis preference (Analysis tab).
    ui.goto("/settings?tab=analysis")
    page.fill("#replay-price_atr", "0.8")
    page.fill("#replay-time_bars", "3")
    page.click("#replay-panel button[type=submit]:has-text('Save')")
    page.wait_for_selector("text=Skill replay tolerance saved.")
    page.fill("#analysis-pivot_left", "4")
    page.click("#analysis-panel button[type=submit]:has-text('Save')")
    page.wait_for_selector("text=Analysis preferences saved.")

    page.reload()
    assert page.input_value("#replay-price_atr") == "0.8"
    assert page.input_value("#replay-time_bars") == "3"
    assert page.input_value("#analysis-pivot_left") == "4"
    ui.goto("/settings")
    assert page.input_value("#chart-price_tolerance_pct") == "0.35"
    ui.shot("05-settings-saved")

    # Reset the replay tolerance: the modal asks, Confirm restores the defaults.
    ui.goto("/settings?tab=analysis")
    resets = requests_to(page, "/settings/replay/reset")
    reset = page.locator("[data-testid=replay-reset]")
    esc_then_cancel(page, reset, "Reset skill replay tolerance to the defaults?")
    assert resets == [] and page.input_value("#replay-price_atr") == "0.8"
    reset.click()
    confirm_modal(page, "Reset to defaults")
    page.wait_for_selector("text=Skill replay tolerance reset to the defaults.")
    assert page.input_value("#replay-price_atr") == "0.5"
    assert page.input_value("#replay-time_bars") == "2"
    # The other panels keep their saved values.
    assert page.input_value("#analysis-pivot_left") == "4"
    ui.shot("06-settings-reset")


def test_d_destructive_actions_ask_in_the_modal(ui: UI, stack: Stack) -> None:
    page = ui.page

    # Delete a lesson.
    lesson_id = seed_lesson(stack)
    ui.goto(f"/lessons/{lesson_id}")
    delete = page.get_by_role("button", name="Delete lesson")
    esc_then_cancel(page, delete, "Delete this lesson?")
    assert stack.query("SELECT count(*) FROM lessons WHERE id = ?", lesson_id) == [(1,)]
    delete.click()
    ui.shot("07-modal-lesson")
    confirm_modal(page, "Delete lesson")
    page.wait_for_url(lambda url: f"/lessons/{lesson_id}" not in url)
    assert stack.query("SELECT count(*) FROM lessons WHERE id = ?", lesson_id) == [(0,)]

    # Delete a memory.
    memory_id = seed_memory(stack)
    ui.goto("/learning?tab=memories")
    item = page.locator(f"[data-memory-id='{memory_id}']").first
    button = item.locator("[data-action=delete-memory]")
    esc_then_cancel(page, button, "Delete this memory?")
    assert item.count() == 1
    assert stack.query("SELECT count(*) FROM memory_links WHERE memory_id = ?", memory_id) == [(1,)]
    button.click()
    confirm_modal(page, "Delete memory")
    page.wait_for_selector(f"[data-memory-id='{memory_id}']", state="detached")
    assert stack.query("SELECT count(*) FROM memory_links WHERE memory_id = ?", memory_id) == [(0,)]

    # Roll back a skill to its earlier approved version.
    skill_id = seed_two_version_skill(stack)
    ui.goto(f"/skills/{skill_id}")
    rollback = page.locator("[data-action=rollback][data-version='1']")
    esc_then_cancel(page, rollback, "Roll back to v1?")
    assert stack.query("SELECT current_version FROM skills WHERE id = ?", skill_id) == [(2,)]
    rollback.click()
    confirm_modal(page, "Roll back to v1")
    page.wait_for_selector("text=Rolled back to v1.")
    assert stack.query("SELECT current_version FROM skills WHERE id = ?", skill_id) == [(1,)]
    ui.shot("08-skill-rolled-back")

    # Delete a persona (a scratch one; the investor stays for the dashboard).
    status, created = api(page, "POST", "/api/personas", {"name": "Scratch persona"})
    assert status == 201, created
    scratch = created["id"]
    ui.goto(f"/personas?edit={scratch}")
    entry = page.locator(f"[data-persona-id='{scratch}']")
    esc_then_cancel(page, entry.locator("[data-testid=persona-delete]"), "Delete the persona")
    assert entry.count() == 1
    entry.locator("[data-testid=persona-delete]").click()
    confirm_modal(page)
    page.wait_for_selector("text=Persona 'Scratch persona' deleted.")
    assert stack.query("SELECT count(*) FROM personas WHERE id = ?", scratch) == [(0,)]

    # Clear agent drawings from the Workspace toolbar.
    open_chart(ui)
    demo = run_demo(page)
    created_ids = {str(a["id"]) for a in demo["created"]}
    clears = requests_to(page, "/api/chart/annotations/clear-agent")
    esc_then_cancel(page, page.locator("#ws-clear"), "Clear agent proposals on")
    assert clears == []
    open_ids = {a["id"] for a in server_annotations(page, SYMBOL) if a["status"] == "proposed"}
    assert created_ids <= open_ids
    page.locator("#ws-clear").click()
    confirm_modal(page, "Clear proposals")
    page.wait_for_selector("text=open agent proposals on")
    assert len(clears) == 1
    still_open = {a["id"] for a in server_annotations(page, SYMBOL) if a["status"] == "proposed"}
    assert not created_ids & still_open

    # Delete the OpenAlgo key, then put the fake one back.
    ui.goto("/settings?tab=secrets")
    delete_key = page.locator("#openalgo-panel button:has-text('Delete key')")
    deletes = requests_to(page, "/settings/openalgo/key/delete")
    esc_then_cancel(page, delete_key, "Delete the stored OpenAlgo API key?")
    assert deletes == [] and delete_key.count() == 1
    delete_key.click()
    confirm_modal(page, "Delete key")
    page.wait_for_selector("text=OpenAlgo API key deleted.")
    assert len(deletes) == 1
    assert stack.query("SELECT count(*) FROM secrets WHERE name = 'openalgo_api_key'") == [(0,)]
    page.fill("#api_key", FAKE_API_KEY)
    page.click("#openalgo-panel button[type=submit]:has-text('Save key')")
    page.wait_for_selector("text=OpenAlgo API key saved.")


def test_d2_custom_timeframe_delete_asks_in_the_modal(ui: UI, stack: Stack) -> None:
    page = ui.page
    ui.goto("/timeframes")
    before = stack.query("SELECT count(*) FROM timeframes WHERE source = 'custom'")[0][0]
    assert before >= 1
    delete = page.locator("[data-testid=tf-custom-list] button:has-text('Delete')").first
    esc_then_cancel(page, delete, "Delete the custom timeframe")
    assert stack.query("SELECT count(*) FROM timeframes WHERE source = 'custom'") == [(before,)]
    delete.click()
    confirm_modal(page, "Delete timeframe")
    page.wait_for_load_state("networkidle")
    assert stack.query("SELECT count(*) FROM timeframes WHERE source = 'custom'") == [(before - 1,)]


def test_e_learning_stop_ends_the_server_run(ui: UI, stack: Stack) -> None:
    page = ui.page
    words = ("Reading the lessons slowly so there is time to stop this run. " * 30).split(" ")
    # Reflection reads lessons: with none it finishes without asking the model.
    seed_lesson(stack)
    stack.fake.queue(Slow(text(*[w + " " for w in words]), delay=0.3))  # type: ignore[arg-type]
    ui.goto("/learning?tab=runs")
    stops = requests_to(page, "/stop")
    page.click("#reflect-start")
    page.wait_for_selector("#reflect-stop:not(.hidden)")
    # Stop once the run is under way on the server (its row says running).
    for _ in range(100):
        rows = stack.query("SELECT status FROM reflection_runs ORDER BY started_at DESC")
        if rows and rows[0][0] == "running":
            break
        page.wait_for_timeout(100)
    rows = stack.query("SELECT status, error FROM reflection_runs ORDER BY started_at DESC")
    assert rows and rows[0][0] == "running", (rows, page.inner_text("#reflect-status"))
    page.click("#reflect-stop")
    page.wait_for_function(
        "() => document.getElementById('reflect-stop').classList.contains('hidden')",
        timeout=30_000,
    )
    assert any("/api/learning/runs/" in url for url in stops), stops
    # The server run itself ended as stopped, long before the slow reply would have.
    for _ in range(150):
        (status,) = stack.query("SELECT status FROM reflection_runs ORDER BY started_at DESC")[0]
        if status != "running":
            break
        page.wait_for_timeout(100)
    assert status == "stopped", status
    assert "stopped" in page.inner_text("#reflect-status").lower()
    ui.shot("09-learning-stopped")


def test_e2_skills_builder_stop_ends_the_server_run(ui: UI, stack: Stack) -> None:
    page = ui.page
    words = ("Reading lessons and skills slowly so there is time to stop. " * 30).split(" ")
    seed_lesson(stack)
    stack.fake.queue(Slow(text(*[w + " " for w in words]), delay=0.3))  # type: ignore[arg-type]
    ui.goto("/skills")
    stops = requests_to(page, "/stop")
    page.click("#build-start")
    page.wait_for_selector("#build-stop:not(.hidden)")
    for _ in range(100):
        rows = stack.query("SELECT status FROM skill_builder_runs ORDER BY started_at DESC")
        if rows and rows[0][0] == "running":
            break
        page.wait_for_timeout(100)
    rows = stack.query("SELECT status FROM skill_builder_runs ORDER BY started_at DESC")
    assert rows and rows[0][0] == "running", (rows, page.inner_text("#build-status"))
    page.click("#build-stop")
    page.wait_for_function(
        "() => document.getElementById('build-stop').classList.contains('hidden')",
        timeout=30_000,
    )
    assert any("/api/skills/build/runs/" in url for url in stops), stops
    for _ in range(150):
        (status,) = stack.query("SELECT status FROM skill_builder_runs ORDER BY started_at DESC")[0]
        if status != "running":
            break
        page.wait_for_timeout(100)
    assert status == "stopped", status
    ui.shot("09b-skills-build-stopped")


# The dashboard: one seeded week (IST 2026-11-02 to 2026-11-08) no other step touches.

WEEK_FROM = "2026-11-02"
WEEK_TO = "2026-11-08"
ALPHA = ("chatgpt_plan", "seed-alpha")
BETA = ("openai_key", "seed-beta")
REFLECT = ("chatgpt_plan", "seed-reflect")
BUILDER = ("chatgpt_plan", "seed-builder")


def _at(day: int, hour_utc: int = 6) -> str:
    # 06:30 UTC is 12:00 IST on the same calendar day.
    return f"2026-11-{day:02d} {hour_utc:02d}:30:00.000000"


def seed_dashboard(stack: Stack) -> None:
    user = admin_id(stack)
    investor = STATE["investor"]
    with contextlib.closing(sqlite3.connect(stack.db_path)) as conn:
        run = conn.execute
        for sid, persona in (("dash-s1", DEFAULT_PERSONA), ("dash-s2", investor)):
            run(
                "INSERT INTO chat_sessions (id, user_id, title, symbol, exchange, created_at,"
                " updated_at, persona_id) VALUES (?, ?, 'Seeded', 'SEEDA', 'NSE', ?, ?, ?)",
                (sid, user, _at(2), _at(2), persona),
            )

        def message(
            mid: str,
            sid: str,
            seq: int,
            day: int,
            model: tuple[str, str],
            symbol: str,
            tf: str,
            persona: str,
            latency: int,
            usage: dict[str, int] | None,
            applied: dict[str, Any],
            annotations: dict[str, Any] | None = None,
        ) -> None:
            run(
                "INSERT INTO chat_messages (id, session_id, seq, role, status, content,"
                " image_attached, model_provider, model_slug, chart_symbol, chart_exchange,"
                " chart_timeframe, persona_id, agent, latency_ms, usage, applied, annotations,"
                " created_at, completed_at) VALUES (?, ?, ?, 'assistant', 'complete', 'Seeded',"
                " 0, ?, ?, ?, 'NSE', ?, ?, 'analyst', ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    sid,
                    seq,
                    model[0],
                    model[1],
                    symbol,
                    tf,
                    persona,
                    latency,
                    json.dumps(usage) if usage else None,
                    json.dumps(applied),
                    json.dumps(annotations) if annotations else None,
                    _at(day),
                    _at(day),
                ),
            )

        def metric(mid: str, counts: tuple[int, int, int, int], edits: dict[str, Any]) -> None:
            proposed, accepted, rejected, edited = counts
            run(
                "INSERT INTO turn_metrics (message_id, proposed, accepted, rejected, edited,"
                " edit_distance, lessons_created, created_at, updated_at, persona_id)"
                " SELECT ?, ?, ?, ?, ?, ?, 0, created_at, created_at, persona_id"
                " FROM chat_messages WHERE id = ?",
                (mid, proposed, accepted, rejected, edited, json.dumps(edits), mid),
            )

        bp = {"id": "seed-bp", "version": 1, "cited": True}
        message(
            "dash-m1", "dash-s1", 1, 2, ALPHA, "SEEDA", "D", DEFAULT_PERSONA, 1000,
            {"total_tokens": 1000}, {"best_practices": [bp], "memories": [], "skills": []},
        )  # fmt: skip
        message(
            "dash-m2", "dash-s2", 1, 3, ALPHA, "SEEDB", "W", investor, 3000,
            {"total_tokens": 3000},
            {
                "best_practices": [bp, {"id": "seed-bp2", "version": 1, "cited": False}],
                "memories": [],
                "skills": [{"id": "seed-skill", "version": 1, "followed": True}],
            },
            {"created": ["dash-ann-1"], "rejected": []},
        )  # fmt: skip
        message(
            "dash-m3", "dash-s1", 2, 4, BETA, "SEEDA", "D", DEFAULT_PERSONA, 4000,
            None, {},
        )  # fmt: skip
        metric("dash-m1", (4, 2, 1, 1), {"a1": {"bars": 4, "atr": 0.5}})
        metric("dash-m2", (3, 1, 1, 1), {"a2": {"bars": -2, "atr": 1.5}})
        metric("dash-m3", (2, 2, 0, 0), {})

        # One agent drawing of dash-m2 that stands rejected, with the reason.
        run(
            "INSERT INTO annotations (id, user_id, symbol, exchange, timeframe, tool, semantic,"
            " author, status, points, created_at, updated_at) VALUES ('dash-ann-1', ?, 'SEEDB',"
            " 'NSE', 'W', 'zone', 'balance', 'agent', 'rejected', '[]', ?, ?)",
            (user, _at(3), _at(3)),
        )
        run(
            "INSERT INTO annotation_events (annotation_id, kind, actor, reason, created_at)"
            " VALUES ('dash-ann-1', 'rejected', 'human', 'Too wide for a balance zone', ?)",
            (_at(3, 7),),
        )

        # One lesson in dash-s1, correcting dash-m1.
        run(
            "INSERT INTO lessons (id, user_id, title, status, symbol, exchange, timeframe,"
            " session_id, agent_message_id, created_at, updated_at) VALUES ('dash-l1', ?,"
            " 'Seeded lesson', 'open', 'SEEDA', 'NSE', 'D', 'dash-s1', 'dash-m1', ?, ?)",
            (user, _at(2, 8), _at(2, 8)),
        )

        # Three decided Reflection proposals.
        for pid, status, day in (
            ("dash-p1", "approved", 3),
            ("dash-p2", "edited", 4),
            ("dash-p3", "rejected", 5),
        ):
            run(
                "INSERT INTO proposals (id, kind, title, content, scope, evidence, fingerprint,"
                " status, created_at, decided_at, model_provider, model_slug) VALUES (?,"
                " 'memory', 'Seeded', '{\"memory\": \"Seeded memory text.\", \"topics\": []}',"
                " '{}', '[]', ?, ?, ?, ?, ?, ?)",
                (pid, f"seed-{pid}", status, _at(day - 1), _at(day), *REFLECT),
            )

        # A skill whose v1 replayed at 50% and v2 at 100%, written by the builder model.
        run(
            "INSERT INTO skills (id, name, title, enabled, created_at, updated_at) VALUES"
            " ('dash-skill', 'seeded-dashboard-skill', 'Seeded dashboard skill', 0, ?, ?)",
            (_at(5), _at(5)),
        )
        for version, rate, matched, passed in ((1, 0.5, 2, 1), (2, 1.0, 2, 2)):
            cursor = run(
                "INSERT INTO skill_versions (skill_id, version, title, description, triggers,"
                " steps, tool_params, body_markdown, source, status, model_provider, model_slug,"
                " created_at) VALUES ('dash-skill', ?, 'Seeded dashboard skill', 'Seeded.',"
                " '{}', '[]', '{}', '# Seeded', 'agent', 'rejected', ?, ?, ?)",
                (version, *BUILDER, _at(5)),
            )
            run(
                "INSERT INTO skill_test_runs (id, skill_version_id, status, started_at,"
                " finished_at, pass_rate, lessons_matched, lessons_passed) VALUES"
                " (?, ?, 'finished', ?, ?, ?, ?, ?)",
                (f"dash-run-{version}", cursor.lastrowid, _at(5), _at(5, 7), rate, matched, passed),
            )
        conn.commit()


def tiles(page: Any) -> dict[str, tuple[str, str]]:
    """Tile key -> (value text, detail text) as shown on the page."""
    out: dict[str, tuple[str, str]] = {}
    cards = page.locator("[data-testid=metrics-tiles] [data-testid^=metrics-tile-]")
    for i in range(cards.count()):
        card = cards.nth(i)
        key = str(card.get_attribute("data-testid")).removeprefix("metrics-tile-")
        # Children: the label, the value and, when there is one, the detail line.
        parts = [t.strip() for t in card.locator(":scope > div").all_inner_texts()]
        out[key] = (parts[1], parts[2] if len(parts) > 2 else "")
    return out


def model_rows(page: Any) -> dict[str, list[str]]:
    rows = page.locator("[data-testid=metrics-models-table] tbody tr")
    out: dict[str, list[str]] = {}
    for i in range(rows.count()):
        row = rows.nth(i)
        out[str(row.get_attribute("data-model-key"))] = [
            c.strip() for c in row.locator("th, td").all_inner_texts()
        ]
    return out


def chart_rows(page: Any, chart_id: str) -> dict[str, list[str]]:
    rows = page.locator(f"[data-testid=metrics-chart-{chart_id}] tbody tr")
    out: dict[str, list[str]] = {}
    for i in range(rows.count()):
        cells = [c.strip() for c in rows.nth(i).locator("th, td").all_text_contents()]
        out[cells[0]] = cells[1:]
    return out


def test_f_learning_dashboard_shows_the_seeded_numbers(ui: UI, stack: Stack) -> None:
    page = ui.page
    seed_dashboard(stack)
    week = f"from={WEEK_FROM}&to={WEEK_TO}&bucket=day"
    ui.goto(f"/learning/dashboard?{week}")
    page.wait_for_selector("[data-testid=metrics-tiles]")
    assert page.locator("[data-testid=metrics-empty]").count() == 0

    assert tiles(page) == {
        "analyses": ("3", ""),
        "acceptance_rate": ("55.6%", "5 of 9 reviewed"),
        "rejection_rate": ("22.2%", "2 of 9 reviewed"),
        "mean_atr": ("1.00 ATR", "2 edited drawings with an ATR"),
        "mean_bars": ("3.0 bars", "2 edited drawings"),
        "lessons_per_session": ("0.50", "1 lessons in 2 sessions"),
        "approval_rate": ("66.7%", "2 of 3 decided, 0 pending"),
        "best_practices_per_analysis": ("1.00", "3 applied in total"),
        "skills_per_analysis": ("0.33", "1 applied, 1 followed"),
    }

    # Trends, read from each chart's own data table (the SVG draws the same numbers).
    reviews = chart_rows(page, "reviews")
    assert reviews["2026-11-02"] == ["50.0%", "25.0%"]
    assert reviews["2026-11-03"] == ["33.3%", "33.3%"]
    assert reviews["2026-11-04"] == ["100.0%", "0.0%"]
    assert reviews["2026-11-05"] == ["No data", "No data"]
    assert chart_rows(page, "proposals")["2026-11-05"] == ["0", "1"]
    assert chart_rows(page, "replay_pass_rate") == {"v1": ["50.0%"], "v2": ["100.0%"]}
    page.wait_for_selector("[data-testid=metrics-chart-reviews] [data-chart-canvas] svg path")
    reasons = page.locator("[data-testid=metrics-reasons]").inner_text()
    assert "Too wide for a balance zone" in reasons

    # The per-model comparison. Research answers are their own column (0
    # here), so they never count as analyses or skew the Analyst figures.
    models = model_rows(page)
    assert models["chatgpt_plan:seed-alpha"] == [
        "seed-alpha (chatgpt_plan)", "2", "0", "7", "42.9%", "28.6%", "1.00 ATR", "3.0 bars",
        "2,000 ms", "2,000", "Not known", "No data", "No data",
    ]  # fmt: skip
    assert models["openai_key:seed-beta"] == [
        "seed-beta (openai_key)", "1", "0", "2", "100.0%", "0.0%", "No data", "No data",
        "4,000 ms", "No data", "Not known", "No data", "No data",
    ]  # fmt: skip
    assert models["chatgpt_plan:seed-reflect"][11] == "66.7%"
    assert models["chatgpt_plan:seed-builder"][12] == "75.0%"
    ui.shot("10-dashboard")
    page.locator("[data-testid=metrics-models]").screenshot(
        path=str(stack.shots / "phase9-10a-models.png")
    )

    # The table sorts by a column.
    page.locator("[data-testid=metrics-models-table] button[data-sort-key=avg_latency_ms]").click()
    first = page.locator("[data-testid=metrics-models-table] tbody tr").first
    assert first.get_attribute("data-model-key") in (
        "chatgpt_plan:seed-alpha",
        "openai_key:seed-beta",
    )

    # Filters, through the form: the persona narrows the analyses to dash-m2.
    page.select_option("#mf-persona", STATE["investor"])
    page.click("text=Apply filters")
    page.wait_for_url(lambda url: "persona=" in url)
    narrowed = tiles(page)
    assert narrowed["analyses"] == ("1", "")
    assert narrowed["acceptance_rate"] == ("33.3%", "1 of 3 reviewed")
    assert narrowed["lessons_per_session"] == ("0.00", "0 lessons in 1 sessions")
    ui.shot("11-dashboard-persona-filter")

    ui.goto(f"/learning/dashboard?{week}&symbol=SEEDA")
    assert tiles(page)["analyses"] == ("2", "")
    ui.goto(f"/learning/dashboard?{week}&model=openai_key:seed-beta")
    by_model = tiles(page)
    assert by_model["analyses"] == ("1", "")
    assert by_model["acceptance_rate"] == ("100.0%", "2 of 2 reviewed")
    assert by_model["approval_rate"][0] == "No data"

    # The JSON API gives the same numbers.
    status, data = api(page, "GET", f"/api/metrics/dashboard?{week}")
    assert status == 200 and data["reviews"]["accepted"] == 5 and data["reviews"]["reviewed"] == 9
    status, data = api(page, "GET", f"/api/metrics/models?{week}")
    alpha = next(m for m in data["models"] if m["key"] == "chatgpt_plan:seed-alpha")
    assert alpha["avg_latency_ms"] == 2000 and alpha["cost"] is None

    # An empty range shows the empty state.
    ui.goto("/learning/dashboard?from=2026-10-01&to=2026-10-07&bucket=day")
    page.wait_for_selector("[data-testid=metrics-empty]")
    assert tiles(page)["acceptance_rate"][0] == "No data"
    assert page.locator("[data-testid=metrics-models-empty]").count() == 1
    ui.shot("12-dashboard-empty-range")

    # Dark theme screenshot of the seeded week.
    ui.goto(f"/learning/dashboard?{week}")
    page.evaluate("() => document.documentElement.classList.add('dark')")
    page.wait_for_timeout(200)
    ui.shot("13-dashboard-dark")


def test_g_no_secret_in_any_page_response_or_log(stack: Stack) -> None:
    issuer = stack.issuer
    with issuer.lock:
        minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    assert minted
    pages = "\n".join(stack.seen)
    assert INVESTOR in pages  # the capture really saw the pages
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")
    bodies = json.dumps(stack.fake.bodies())
    for value in [*minted, FAKE_API_KEY]:
        assert value not in pages and value not in logs and value not in bodies
    # The admin password never reaches a page, a log or the model.
    assert stack.password not in pages and stack.password not in logs
    assert stack.password not in bodies
