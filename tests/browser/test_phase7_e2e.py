"""Phase 7 end to end: reflect, review proposals, apply and cite, reflect again.

The same stack as the Phase 5 and 6 tests (tests/browser/test_chat_e2e.py):
the real app in a subprocess with the seeded fake OpenAlgo, the synthetic
Sign in with ChatGPT issuer and the fake Responses server, all on 127.0.0.1.

Covered, in the order a user would go:

(a) four lessons are seeded (three about weekly balance zones with 3 touches,
    one marked important about the 20/50 EMA on daily). "Reflect on recent
    learnings" on the Learning page starts a run: the scripted Reflection
    model lists and reads lessons, checks existing knowledge and proposes a
    memory, a best practice backed by 3 lessons, a preference change
    (balance touches 3) and a skill draft, plus a best practice backed by one
    ordinary lesson, which the tool refuses. The four cards appear while the
    run is still streaming.
(b) review: approve the memory, edit then approve the best practice, approve
    the preference, reject the skill draft with a reason. The memory is in
    Agno's memory table under the fixed user id, the best practice is v1 and
    enabled, analysis_prefs holds the new value and the card offers Undo.
(c) a Workspace analysis: the fake Analyst receives the applied memory, best
    practice and preferences in its request, cites them in the brief, and the
    message's applied field stores their ids and versions with cited=true.
(d) "reflect on what you learned" in the chat goes to the Reflection agent,
    which sees the rejected skill draft in list_existing_knowledge; proposing
    it again with the same lessons is refused, so nothing new is queued.
(e) no console errors, and no token or key in any page, response or log.

Opt in with ``uv run pytest -m browser tests/browser/test_phase7_e2e.py``;
screenshots go to COPILOT_BROWSER_SHOTS (default: a temp folder), named
phase7-*.png.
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
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session as OrmSession

from tests.browser.chat_fake import Slow
from tests.browser.conftest import cancel_modal, confirm_modal, fail_on_native_dialogs
from tests.browser.llm_server import PLAN_VISION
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
from tests.fixtures.reflection_fixtures import make_lesson

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")

AGNO_USER = "copilot-local-user"
MEMORY_TEXT = "The user always uses the 20 and 50 EMA on the daily chart."
BP_TITLE = "Weekly balance zones"
BP_RULE = "Mark a balance zone only after at least 3 touches on both edges on the weekly chart."
BP_EDITED_RULES = [
    "Mark a weekly balance zone only after at least 3 touches on both edges.",
    "Count a touch only when a candle wick or body reaches the edge.",
]
SKILL_TITLE = "Weekly balance routine"
REJECT_REASON = "Not a routine I follow yet; keep it as a best practice only."
SUMMARY = (
    "I read the lessons and filed four proposals for your review. "
    "One more best practice had too little evidence and was not filed."
)
SECOND_SUMMARY = (
    "Nothing new to propose: the weekly balance routine was rejected before and no new "
    "lessons support it."
)
QUESTION = "Do a top-down analysis and mark the balance zone"


# The browser.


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
                if "image/" not in (response.headers.get("content-type") or ""):
                    self.stack.seen.append(response.text())

    def shot(self, name: str) -> None:
        self.page.screenshot(path=str(self.stack.shots / f"phase7-{name}.png"), full_page=True)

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


def set_role_model(ui: UI, role: str, slug: str) -> None:
    """Pick a role's model on Settings > Models."""
    ui.goto("/settings?tab=models")
    form = ui.page.locator(f"form:has(#override-{role})")
    form.locator("select").select_option(slug)
    form.get_by_role("button", name="Save").click()
    ui.page.wait_for_load_state("networkidle")
    ui.goto("/settings?tab=models")
    assert ui.page.locator(f"#override-{role}").input_value() == slug


def send(ui: UI, message: str) -> Any:
    before = ui.page.locator(".chat-msg-assistant").count()
    ui.page.fill("#chat-input", message)
    ui.page.press("#chat-input", "Enter")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
    )
    return ui.page.locator(".chat-msg-assistant").last


def card(ui: UI, kind: str) -> Any:
    return ui.page.locator(f"#reflect-proposals article[data-kind='{kind}']")


def wait_status(ui: UI, proposal_id: str, status: str) -> None:
    ui.page.wait_for_selector(f"article[data-proposal-id='{proposal_id}'][data-status='{status}']")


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


def applied_block(body: dict[str, Any]) -> str:
    """The fenced "Applied knowledge" section of an Analyst request, or ""."""
    for chunk in _strings(body):
        found = re.search(
            r"## Applied knowledge \(approved by the user\).*?```text\n(.*?)\n```", chunk, re.S
        )
        if found:
            return found.group(1)
    return ""


def citations(block: str) -> list[str]:
    """The labels the context tells the Analyst to cite, read from the block itself."""
    labels = [
        m.group(1)
        for m in re.finditer(
            r"^((?:Best practice \[B\d+\] '[^\n]*?' v\d+)|(?:Memory \[M\d+\] '[^\n]*?')) \[",
            block,
            re.M,
        )
    ]
    prefs = re.search(r"cite as Preferences '<name>=<value>'\): (.*)$", block, re.M)
    if prefs:
        labels += [f"Preferences '{item.strip()}'" for item in prefs.group(1).split(", ")]
    return labels


def tool_outputs(body: dict[str, Any]) -> list[str]:
    return [
        str(item.get("output"))
        for item in body.get("input") or []
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]


# Seeding.


def seed_lessons(stack: Stack) -> list[str]:
    """Three weekly balance lessons and one important daily EMA lesson, for the admin."""
    engine = create_engine(f"sqlite:///{stack.db_path}")
    try:
        with OrmSession(engine) as db:
            (user_id,) = db.execute(sql_text("SELECT id FROM users WHERE username = 'admin'")).one()
            return [
                make_lesson(
                    db,
                    user_id,
                    title="Balance zone needs 3 touches",
                    explanation=(
                        "I only mark a balance zone after at least 3 touches on both edges "
                        "on the weekly chart."
                    ),
                    days=0,
                ),
                make_lesson(
                    db,
                    user_id,
                    title="Weekly balance on RELIANCE",
                    explanation=(
                        "Three touches on the top and the bottom before it counts as balance."
                    ),
                    days=1,
                ),
                make_lesson(
                    db,
                    user_id,
                    title="Too early to call balance",
                    explanation=(
                        "Only two touches on the lower edge, so it is not a balance zone yet; "
                        "wait for 3 touches on both edges."
                    ),
                    days=2,
                ),
                make_lesson(
                    db,
                    user_id,
                    title="Daily EMAs",
                    explanation="I always use the 20 and 50 EMA on the daily chart.",
                    important=True,
                    timeframe="D",
                    days=3,
                ),
            ]
    finally:
        engine.dispose()


# The scripted Reflection runs.


def _call(tool: str, /, **arguments: Any) -> Reply:
    return Reply(function_calls=[(tool, arguments)])


def _calls(*calls: tuple[str, dict[str, Any]]) -> Reply:
    return Reply(function_calls=list(calls))


def skill_draft_args(ids: list[str]) -> dict[str, Any]:
    return {
        "title": SKILL_TITLE,
        "name": "weekly-balance-routine",
        "description": "Find weekly balance zones the way the user marks them.",
        "steps": [
            {"action": "Find confirmed swings on the weekly chart", "tool": "detect_swings"},
            {
                "action": "Keep balance zones with 3 touches on both edges",
                "tool": "detect_balance_zones",
                "params": {"balance_min_touches": 3},
            },
        ],
        "parameters": {"min_touches": 3},
        "timeframes": ["W"],
        "evidence": [{"lesson_id": ids[0]}, {"lesson_id": ids[1]}],
        "rationale": "The same two steps appear in the lessons.",
        "confidence": "low",
    }


def script_first_reflection(stack: Stack, ids: list[str]) -> None:
    stack.fake.queue(
        _call("list_lessons", limit=20),
        _calls(("get_lesson", {"lesson_id": ids[0]}), ("get_lesson", {"lesson_id": ids[3]})),
        _call("list_existing_knowledge"),
        _call(
            "propose_memory",
            title="Uses 20/50 EMA on daily",
            memory=MEMORY_TEXT,
            topics=["indicators", "ema"],
            evidence=[{"lesson_id": ids[3], "quote": "20 and 50 EMA on the daily chart"}],
            rationale="Stated directly in a lesson marked important.",
            confidence="high",
            scope={"timeframes": ["D"]},
        ),
        _call(
            "propose_best_practice",
            title=BP_TITLE,
            body="A weekly balance zone needs repeated touches on both edges.",
            rules=[BP_RULE],
            evidence=[
                {"lesson_id": ids[0], "quote": "at least 3 touches on both edges"},
                {"lesson_id": ids[1], "quote": "Three touches on the top and the bottom"},
                {"lesson_id": ids[2], "quote": "Only two touches on the lower edge"},
            ],
            rationale="Three lessons repeat the same touch rule.",
            confidence="high",
            scope={"timeframes": ["W"], "task_tags": ["balance_zone"]},
        ),
        _call(
            "propose_preference_change",
            title="Balance zones need 3 touches",
            changes={"balance_min_touches": 3},
            evidence=[
                {"lesson_id": ids[0], "quote": "at least 3 touches"},
                {"lesson_id": ids[2], "quote": "wait for 3 touches"},
            ],
            rationale="The user keeps asking for 3 touches.",
            confidence="medium",
        ),
        _call("propose_skill_draft", **skill_draft_args(ids)),
        _call(
            "propose_best_practice",
            title="Balance needs a weekly close",
            body="Only call balance after a weekly close inside the range.",
            rules=["Wait for a weekly close inside the range before calling balance."],
            evidence=[{"lesson_id": ids[1], "quote": "before it counts as balance"}],
            rationale="One lesson.",
        ),
    )
    # The summary streams slowly, so the proposal cards are on the page while
    # the run is still going.
    words = SUMMARY.split(" ")
    stack.fake.queue(Slow(text(*[w + " " for w in words]), delay=0.12))  # type: ignore[arg-type]


# Shared between the tests of this module (they run in file order).
STATE: dict[str, Any] = {}


def test_a_reflect_button_files_proposals_live(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    refresh_models(ui)
    set_role_model(ui, "analyst", PLAN_VISION)
    set_role_model(ui, "reflection", PLAN_VISION)
    ids = seed_lessons(stack)
    STATE["lessons"] = ids
    script_first_reflection(stack, ids)
    first_request = len(stack.fake.bodies())

    ui.goto("/learning?tab=runs")
    page.wait_for_selector("#learning-tabs[data-ready='1']")
    page.click("#reflect-start")
    # Live: all four cards are rendered while the run is still running.
    page.wait_for_function(
        "() => document.querySelectorAll('#reflect-proposals article[data-proposal-id]')"
        ".length === 4 && !document.getElementById('reflect-stop').classList.contains('hidden')"
    )
    ui.shot("01-reflection-live")
    page.wait_for_function("() => !document.getElementById('reflect-start').disabled")
    page.wait_for_function(
        "(s) => document.getElementById('reflect-summary').textContent.trim() === s",
        arg=SUMMARY,
    )
    ui.capture()
    kinds = page.eval_on_selector_all(
        "#reflect-proposals article[data-proposal-id]", "els => els.map(e => e.dataset.kind)"
    )
    assert sorted(kinds) == ["best_practice", "memory", "preference", "skill_draft"]
    assert page.locator("#runs-history").inner_text().strip()
    ui.shot("02-reflection-done")

    # What reached the model: only the Reflection tools; the refusal came back to it.
    bodies = stack.fake.bodies()[first_request:]
    sent_tools = {t.get("name") for t in bodies[0].get("tools", [])}
    assert sent_tools == {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "propose_memory",
        "propose_best_practice",
        "propose_preference_change",
        "propose_skill_draft",
    }
    outputs = [o for body in bodies for o in tool_outputs(body)]
    assert any(
        "refused: a best practice needs evidence from at least 3 lessons" in o for o in outputs
    )

    rows = stack.query(
        "SELECT id, kind, title, status, evidence FROM proposals ORDER BY created_at"
    )
    assert [r[3] for r in rows] == ["pending"] * 4
    assert "Balance needs a weekly close" not in {r[2] for r in rows}
    by_kind = {r[1]: r for r in rows}
    assert json.loads(by_kind["best_practice"][4])["count"] == 3
    STATE["proposals"] = {kind: row[0] for kind, row in by_kind.items()}
    (run_status, run_summary, lesson_ids) = stack.query(
        "SELECT status, summary, lesson_ids FROM reflection_runs ORDER BY started_at DESC"
    )[0]
    assert run_status == "complete" and run_summary == SUMMARY
    assert set(json.loads(lesson_ids)) == set(ids)


def test_b_review_proposals(ui: UI, stack: Stack) -> None:
    page = ui.page
    ids = STATE["proposals"]
    ui.goto("/learning?tab=proposals")
    page.wait_for_selector("#learning-tabs[data-ready='1']")
    ui.shot("03-proposals-tab")

    def article(kind: str) -> Any:
        return page.locator(f"article[data-proposal-id='{ids[kind]}']")

    # Approve the memory.
    article("memory").locator("[data-action=approve]").click()
    wait_status(ui, ids["memory"], "approved")

    # Edit the best practice's rules, then approve.
    bp = article("best_practice")
    bp.locator("summary", has_text="Edit then approve").click()
    bp.locator("textarea[name=rules]").fill("\n".join(BP_EDITED_RULES))
    bp.get_by_role("button", name="Save and approve").click()
    wait_status(ui, ids["best_practice"], "edited")

    # Approve the preference change: the card then offers Undo.
    article("preference").locator("[data-action=approve]").click()
    wait_status(ui, ids["preference"], "approved")
    page.wait_for_selector(
        f"article[data-proposal-id='{ids['preference']}'] [data-action=undo-preference]"
    )

    # Reject the skill draft with a reason.
    skill = article("skill_draft")
    assert "Keep draft" in skill.locator("[data-action=approve]").inner_text()
    skill.locator("summary", has_text="Reject").click()
    skill.locator("textarea[name=reason]").fill(REJECT_REASON)
    skill.get_by_role("button", name="Reject proposal").click()
    wait_status(ui, ids["skill_draft"], "rejected")
    ui.capture()
    # Each decided card replaced the old one in place (no card nested in a card).
    assert page.locator("article article").count() == 0
    for proposal_id in ids.values():
        assert page.locator(f"article[data-proposal-id='{proposal_id}']").count() == 1
        assert (
            page.locator(f"article[data-proposal-id='{proposal_id}'] [data-action=approve]").count()
            == 0
        )
    ui.shot("04-proposals-decided")

    # The memory is in Agno's own table, under the fixed user id.
    (memory_ref,) = stack.query("SELECT result_ref FROM proposals WHERE id = ?", ids["memory"])[0]
    memory_id = json.loads(memory_ref)["memory_id"]
    agno_path = stack.db_path.parent / "agno.db"
    with contextlib.closing(sqlite3.connect(agno_path)) as conn:
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if "memor" in r[0]
        ]
        assert tables, "Agno has no memory table"
        found = conn.execute(
            f"SELECT memory, user_id FROM {tables[0]} WHERE memory_id = ?",  # noqa: S608
            (memory_id,),
        ).fetchall()
    assert len(found) == 1
    assert MEMORY_TEXT in str(found[0][0]) and found[0][1] == AGNO_USER
    STATE["memory_id"] = memory_id

    # The best practice is v1, enabled, with the edited rules.
    (bp_ref,) = stack.query("SELECT result_ref FROM proposals WHERE id = ?", ids["best_practice"])[
        0
    ]
    bp_id = json.loads(bp_ref)["best_practice_id"]
    (version, enabled) = stack.query(
        "SELECT current_version, enabled FROM best_practices WHERE id = ?", bp_id
    )[0]
    assert (version, bool(enabled)) == (1, True)
    (rules,) = stack.query(
        "SELECT rules FROM best_practice_versions WHERE best_practice_id = ? AND version = 1",
        bp_id,
    )[0]
    assert json.loads(rules) == BP_EDITED_RULES
    STATE["bp_id"] = bp_id

    # analysis_prefs changed, and the previous value is kept for undo.
    (prefs,) = stack.query("SELECT value_json FROM app_settings WHERE key = 'analysis_prefs'")[0]
    assert json.loads(prefs)["balance_min_touches"] == 3
    (pref_ref,) = stack.query("SELECT result_ref FROM proposals WHERE id = ?", ids["preference"])[0]
    assert json.loads(pref_ref)["previous"]["balance_min_touches"] == 2

    # The rejection and its reason are remembered.
    (status, reason) = stack.query(
        "SELECT status, decision_reason FROM proposals WHERE id = ?", ids["skill_draft"]
    )[0]
    assert (status, reason) == ("rejected", REJECT_REASON)

    # The other tabs show the results.
    ui.goto("/learning?tab=best-practices")
    item = page.locator(f"[data-best-practice-id='{bp_id}']").first
    assert BP_EDITED_RULES[1] in item.inner_text()
    # The switch disables it (after the in-page modal: Cancel keeps it on) and
    # enables it again with no question; the card is re-rendered in place.
    switch = f"article[data-best-practice-id='{bp_id}'] [data-action=toggle-best-practice]"
    page.locator(switch).click()
    cancel_modal(page)
    assert stack.query("SELECT enabled FROM best_practices WHERE id = ?", bp_id)[0][0] == 1
    for expected in (0, 1):
        page.locator(switch).click()
        if expected == 0:
            confirm_modal(page, "Disable best practice")
        page.wait_for_function(
            "([id, on]) => document.querySelector(`article[data-best-practice-id='${id}']"
            " [data-action=toggle-best-practice]`)?.dataset.enabled === on",
            arg=[bp_id, str(expected)],
        )
        assert (
            stack.query("SELECT enabled FROM best_practices WHERE id = ?", bp_id)[0][0] == expected
        )
    assert page.locator("article article").count() == 0
    ui.shot("05-best-practices-tab")
    ui.goto("/learning?tab=memories")
    assert MEMORY_TEXT in page.locator(f"[data-memory-id='{memory_id}']").first.inner_text()
    ui.shot("06-memories-tab")


def test_c_analysis_applies_and_cites(ui: UI, stack: Stack) -> None:
    page = ui.page
    seen: dict[str, Any] = {}

    def look(body: dict[str, Any]) -> Reply:
        seen["block"] = applied_block(body)
        seen["labels"] = citations(seen["block"])
        return _call("get_chart_state")

    def brief(body: dict[str, Any]) -> Reply:
        chart_state = last_result(body, "get_chart_state")["result_id"]
        applied = "\n".join(f"- {label}" for label in seen["labels"])
        answer = (
            "## Facts\n"
            f"- The chart is {SYMBOL} NSE on D [{chart_state}].\n"
            "## Interpretation\n"
            "Balance zones are only valid with 3 touches on both edges on the weekly; "
            "the daily read uses the 20 and 50 EMA.\nConfidence: medium\n"
            "## Drawings proposed\n"
            "None.\n"
            "## Applied\n"
            f"{applied}\n"
            "## Note\n"
            "Not financial advice.\n"
        )
        return text(*[answer[i : i + 40] for i in range(0, len(answer), 40)])

    stack.fake.queue(look, brief)  # type: ignore[arg-type]
    open_chart(ui)
    page.click("#chat-new")
    msg = send(ui, QUESTION)
    wait_finished(ui)
    ui.capture()

    # The fake Analyst received the approved knowledge in its context.
    block = seen["block"]
    assert block, "no Applied knowledge section reached the Analyst"
    assert MEMORY_TEXT in block
    for rule in BP_EDITED_RULES:
        assert rule in block
    assert BP_RULE not in block  # the edited text, not the proposed one
    assert "balance_min_touches=3" in block
    labels = seen["labels"]
    assert f"Best practice [B1] '{BP_TITLE}' v1" in labels
    assert any(label.startswith("Memory [M1] '") for label in labels)
    assert "Preferences 'balance_min_touches=3'" in labels

    # The brief cites them on screen.
    cited = msg.locator(".chat-brief-applied").inner_text()
    assert f"Best practice [B1] '{BP_TITLE}' v1" in cited
    assert "Memory [M1] '" in cited and "balance_min_touches=3" in cited
    msg.locator("[data-slot=body]").screenshot(path=str(stack.shots / "phase7-07-brief-cites.png"))
    ui.shot("07-analysis")

    # The message's applied field stores ids and versions, with cited flags.
    (message_id, raw) = stack.query(
        "SELECT id, applied FROM chat_messages WHERE role = 'assistant' ORDER BY created_at DESC"
    )[0]
    applied = json.loads(raw)
    memories = applied["memories"]
    practices = applied["best_practices"]
    assert [m["id"] for m in memories] == [STATE["memory_id"]]
    assert isinstance(memories[0]["version"], int) and memories[0]["cited"] is True
    assert [(p["id"], p["version"], p["cited"]) for p in practices] == [(STATE["bp_id"], 1, True)]
    assert "balance_min_touches" in applied["preferences"]["changed"]
    # Per-turn counters were recorded for Phase 9.
    assert stack.query("SELECT proposed FROM turn_metrics WHERE message_id = ?", message_id)


def test_d_chat_reflection_routes_and_respects_the_rejection(ui: UI, stack: Stack) -> None:
    page = ui.page
    ids = STATE["lessons"]
    knowledge: dict[str, str] = {}

    def again(body: dict[str, Any]) -> Reply:
        knowledge["text"] = "\n".join(tool_outputs(body))
        return _call("propose_skill_draft", **skill_draft_args(ids))

    first_request = len(stack.fake.bodies())
    stack.fake.queue(_call("list_existing_knowledge"), again, text(SECOND_SUMMARY))  # type: ignore[arg-type]
    proposals_before = stack.query("SELECT count(*) FROM proposals")[0][0]

    open_chart(ui)
    if page.is_checked("#chat-image"):
        page.uncheck("#chat-image")
    msg = send(ui, "reflect on what you learned")
    wait_finished(ui)
    ui.capture()
    assert SECOND_SUMMARY in msg.locator("[data-slot=body]").inner_text()
    names = msg.locator(".chat-tool .chat-tool-name").all_inner_texts()
    assert names == ["list_existing_knowledge", "propose_skill_draft"], names
    ui.shot("08-chat-reflection")

    # The Reflection agent answered, not the Analyst.
    bodies = stack.fake.bodies()[first_request:]
    assert "You are the Reflection agent" in str(bodies[0].get("instructions", ""))
    assert "propose_memory" in {t.get("name") for t in bodies[0].get("tools", [])}
    (trace,) = stack.query(
        "SELECT context_trace FROM chat_messages WHERE role = 'assistant' ORDER BY created_at DESC"
    )[0]
    assert json.loads(trace)["route"] == "reflection"

    # It saw the rejection, and proposing the same draft again was refused.
    assert SKILL_TITLE in knowledge["text"] and REJECT_REASON in knowledge["text"]
    refusal = "\n".join(tool_outputs(bodies[-1]))
    assert "rejected this before" in refusal, refusal
    assert stack.query("SELECT count(*) FROM proposals")[0][0] == proposals_before
    pending_skills = stack.query(
        "SELECT count(*) FROM proposals WHERE kind = 'skill_draft' AND status = 'pending'"
    )[0][0]
    assert pending_skills == 0

    # The run is listed with its chat trigger.
    ui.goto("/learning?tab=runs")
    page.wait_for_selector("#runs-history")
    assert (
        stack.query("SELECT trigger FROM reflection_runs ORDER BY started_at DESC")[0][0] == "chat"
    )
    ui.shot("09-runs-tab")


def test_e_no_secret_in_any_page_response_or_log(stack: Stack) -> None:
    issuer = stack.issuer
    with issuer.lock:
        minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    assert minted
    pages = "\n".join(stack.seen)
    assert BP_TITLE in pages  # the capture really saw the Learning page
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")
    for value in minted:
        assert value not in pages and value not in logs
    assert FAKE_API_KEY not in pages and FAKE_API_KEY not in logs
    bodies = json.dumps(stack.fake.bodies())
    for value in minted:
        assert value not in bodies
    assert FAKE_API_KEY not in bodies
