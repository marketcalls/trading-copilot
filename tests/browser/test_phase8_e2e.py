"""Phase 8 end to end: build skills on request, replay, approve, apply and cite, roll back.

The same stack as the Phase 5 to 7 tests (tests/browser/test_chat_e2e.py):
the real app in a subprocess with the seeded fake OpenAlgo, the synthetic
Sign in with ChatGPT issuer and the fake Responses server, all on 127.0.0.1.

Seeded straight into the app's database before the first run: the cached
daily bars of a made-up symbol whose weekly chart has a three-touch range
and a two-touch range (tests/fixtures/weekly_balance.py), three weekly
balance-zone lessons whose final geometry keeps the three-touch range, one
lesson that rejects the two-touch range, a lesson image, an approved best
practice and a pending skill_draft proposal.

Covered, in the order a user would go:

(a) "Build skills from recent learnings" on the Skills page: the scripted
    Skill-builder model reads the lessons, knowledge, skills and skill
    drafts, drafts "weekly-balance-zones" with balance_min_touches 2,
    replays it (75%), adjusts the touches to 3 in a new version, replays
    again (100%, previous 75%) and finishes. The draft card appears while
    the run is still streaming. Replay never asks OpenAlgo for bars.
(b) the detail page: the diff between the two versions, the examples (lesson
    links and the lesson image), the per-lesson replay results; approving
    the tuned version (no warning) makes it current; it is enabled.
(c) a Workspace analysis on W: the fake Analyst receives the skill in its
    context, follows it, its detect_balance_zones result carries the skill's
    parameters (read from the request the fake received), the brief cites
    "Skill 'weekly-balance-zones' v2" and the message's applied field
    stores the skill id and version.
(d) a second build proposes an edit (v3, touches 5) whose replay is worse
    (25%): the approve panel warns; approving it, then rolling back to v2,
    and the next analysis uses v2's parameters again.
(e) disabling the skill: the next analysis has no skill in its context and
    no skill tools.
(f) export: the bundle passes Agno's validator and holds no scripts; imports
    with a scripts/ folder or a path traversal are refused on the page.
(g) the pending skill_draft proposal becomes a skill draft from the Learning
    page.
(h) no console errors, and no token or key in any page, response or log.

Version numbers: the builder's tuning step is itself a reviewed version (v2
of the draft it just wrote), so the version the user approves first is v2
and the later edit is v3.

Opt in with ``uv run pytest -m browser tests/browser/test_phase8_e2e.py``;
screenshots go to COPILOT_BROWSER_SHOTS (default: a temp folder), named
phase8-*.png.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session as OrmSession

from tests.browser.chat_fake import Slow
from tests.browser.conftest import confirm_modal, fail_on_native_dialogs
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
from tests.fixtures import image_files
from tests.fixtures import weekly_balance as wb
from tests.fixtures.fake_openalgo import FAKE_API_KEY
from tests.fixtures.replay_fixtures import Correction, make_lesson

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")

SKILL_NAME = "weekly-balance-zones"
SKILL_TITLE = "Weekly balance zones"
BP_TITLE = "Weekly balance needs three touches"
DRAFT_PROPOSAL_TITLE = "Daily EMA trend check"
QUOTE_THREE = "three touches on each edge"
QUOTE_TWO = "only two touches per edge"
IMAGE_CAPTION = "My weekly balance box drawn by hand"
FIRST_SUMMARY = (
    "I drafted Weekly balance zones from your weekly lessons and tuned it to three "
    "touches: the replay pass rate went from 75% to 100%."
)
SECOND_SUMMARY = "I proposed v3 with five touches; its replay is worse, so review it with care."
QUESTION = "Do a top-down analysis and mark the balance zone"
REFUSED_LOAD = "the server responded with a status of 422"


# The browser.


@dataclass
class UI:
    page: Any
    context: Any
    stack: Stack
    responses: list[Any] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Console errors a step provokes on purpose (the browser's own line for a
    # refused import); anything else fails the test.
    expected: list[str] = field(default_factory=list)

    def capture(self) -> None:
        self.stack.seen.append(self.page.content())
        pending, self.responses = self.responses, []
        for response in pending:
            with contextlib.suppress(Exception):
                kind = response.headers.get("content-type") or ""
                if "image/" not in kind and "application/zip" not in kind:
                    self.stack.seen.append(response.text())

    def shot(self, name: str) -> None:
        self.page.screenshot(path=str(self.stack.shots / f"phase8-{name}.png"), full_page=True)

    def goto(self, path: str) -> None:
        self.page.goto(self.stack.base_url + path)
        self.capture()

    def unexpected(self) -> list[str]:
        return [e for e in self.errors if not any(x in e for x in self.expected)]


@pytest.fixture
def ui(stack: Stack, chromium: Any) -> Iterator[UI]:
    context = chromium.new_context(viewport={"width": 1600, "height": 1100}, accept_downloads=True)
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
        assert view.unexpected() == [], "\n".join(view.unexpected())
    finally:
        context.close()


def set_role_model(ui: UI, role: str, slug: str) -> None:
    ui.goto("/settings?tab=models")
    form = ui.page.locator(f"form:has(#override-{role})")
    form.locator("select").select_option(slug)
    form.get_by_role("button", name="Save").click()
    ui.page.wait_for_load_state("networkidle")
    ui.goto("/settings?tab=models")
    assert ui.page.locator(f"#override-{role}").input_value() == slug


def csrf(page: Any) -> str:
    return str(page.get_attribute('meta[name="csrf-token"]', "content") or "")


def send(ui: UI, message: str) -> Any:
    before = ui.page.locator(".chat-msg-assistant").count()
    ui.page.fill("#chat-input", message)
    ui.page.press("#chat-input", "Enter")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
    )
    return ui.page.locator(".chat-msg-assistant").last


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


def skills_block(body: dict[str, Any]) -> str:
    """The fenced "Skills (approved by the user)" section of an Analyst request, or ""."""
    for chunk in _strings(body):
        found = re.search(r"## Skills \(approved by the user\).*?```text\n(.*?)\n```", chunk, re.S)
        if found:
            return found.group(1)
    return ""


def tool_names(body: dict[str, Any]) -> set[str]:
    return {str(t.get("name")) for t in body.get("tools") or [] if isinstance(t, dict)}


def tool_outputs(body: dict[str, Any]) -> list[str]:
    return [
        str(item.get("output"))
        for item in body.get("input") or []
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]


# Seeding.


def _engine(stack: Stack) -> Any:
    return create_engine(f"sqlite:///{stack.db_path}")


def seed_learnings(stack: Stack) -> dict[str, Any]:
    """Cached bars, four weekly lessons, an approved best practice, a pending skill draft."""
    from app.services.learning import best_practices, proposals

    engine = _engine(stack)
    try:
        with OrmSession(engine) as db:
            (user_id,) = db.execute(sql_text("SELECT id FROM users WHERE username = 'admin'")).one()
            rows = wb.store(db)
            end = wb.last_day(rows) + wb.DAY  # the Saturday after the last week
            lessons: list[str] = []
            zone_a: dict[str, Any] = {}
            for n, weeks_back in enumerate((6, 3, 0)):
                as_of = end - weeks_back * 7 * wb.DAY
                ranges = wb.zones_at(db, as_of)
                zone_a = ranges.a
                correction = (
                    Correction("accept", ranges.a)
                    if n == 1
                    else Correction("edit", wb.shifted(ranges.a, 6.0), ranges.a)
                )
                lessons.append(
                    make_lesson(
                        db,
                        user_id,
                        [correction],
                        as_of=as_of,
                        symbol=wb.SYMBOL,
                        timeframe="W",
                        title=f"Weekly balance on {wb.SYMBOL} ({n + 1})",
                        explanation=(
                            f"I mark a weekly balance zone only after {QUOTE_THREE}; "
                            "the edges are the range high and low."
                        ),
                        created_index=n,
                    )
                )
            ranges = wb.zones_at(db, end - wb.DAY)
            rejected = make_lesson(
                db,
                user_id,
                [Correction("reject", ranges.b)],
                as_of=end - wb.DAY,
                symbol=wb.SYMBOL,
                timeframe="W",
                title="Not balance yet",
                explanation=f"Rejected: {QUOTE_TWO}, so it is not a balance zone yet.",
                created_index=9,
            )
            best_practices.create(
                db,
                title=BP_TITLE,
                body="A weekly balance zone needs repeated touches on both edges.",
                rules=["Mark a weekly balance zone only after three touches on each edge."],
                scope={"timeframes": ["W"], "task_tags": ["balance_zone"]},
                evidence=None,
            )
            draft = proposals.create(
                db,
                "skill_draft",
                title=DRAFT_PROPOSAL_TITLE,
                content={
                    "name": "daily-ema-trend",
                    "description": "Read the daily trend from the 20 and 50 EMA.",
                    "steps": ["Classify the daily trend", "Check the 20 and 50 EMA"],
                    "parameters": {},
                    "tools": ["classify_trend"],
                },
                scope={"timeframes": ["D"]},
                evidence=[{"lesson_id": lessons[0], "quote": QUOTE_THREE}],
                rationale="Seen in the lessons.",
                confidence="low",
                model_provider="chatgpt_plan",
                model_slug=PLAN_VISION,
            )
            assert draft.proposal is not None, draft.reason
            proposal_id = draft.proposal.id
            return {
                "user_id": user_id,
                "lessons": lessons,
                "rejected": rejected,
                "zone_a": zone_a,
                "zone_b": ranges.b,
                "proposal_id": proposal_id,
                "cached_rows": len(rows),
            }
    finally:
        engine.dispose()


def attach_image_to_lesson(ui: UI, lesson_id: str) -> str:
    """Upload a PNG through the real attachments API and file it under a lesson."""
    data = base64.b64encode(image_files.png(64, 48, (30, 120, 200))).decode("ascii")
    status, body = ui.page.evaluate(
        """async ([b64, token, caption]) => {
          const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
          const form = new FormData();
          form.append('files', new Blob([bytes], { type: 'image/png' }), 'box.png');
          form.append('caption', caption);
          const r = await fetch('/api/attachments', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'X-CSRF-Token': token, Accept: 'application/json' }, body: form });
          return [r.status, await r.json()];
        }""",
        [data, csrf(ui.page), IMAGE_CAPTION],
    )
    assert status == 201, body
    attachment_id = str(body["attachments"][0]["id"])
    engine = _engine(ui.stack)
    try:
        with engine.begin() as conn:
            conn.execute(
                sql_text("UPDATE attachments SET lesson_id = :lesson WHERE id = :id"),
                {"lesson": lesson_id, "id": attachment_id},
            )
    finally:
        engine.dispose()
    return attachment_id


# The scripted Skill-builder runs.


def _call(tool: str, /, **arguments: Any) -> Reply:
    return Reply(function_calls=[(tool, arguments)])


def _calls(*calls: tuple[str, dict[str, Any]]) -> Reply:
    return Reply(function_calls=list(calls))


def skill_spec(touches: int, *, with_name: bool, image_id: str | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "title": SKILL_TITLE,
        "description": (
            "Mark weekly balance zones the way the user does: a range whose high and low are "
            "each touched several times."
        ),
        "triggers": {
            "timeframes": ["W"],
            "task_tags": ["balance_zone"],
            "phrases": ["balance zone"],
        },
        "steps": [
            "Call detect_balance_zones on the weekly chart",
            "Keep only zones whose high and low are each touched enough times",
            "Draw the newest such zone with its high and low as the edges",
        ],
        "tool_params": {"balance_min_touches": touches},
        "allowed_tools": ["detect_balance_zones"],
    }
    if with_name:
        spec["name"] = SKILL_NAME
    if image_id:
        spec["examples"] = [{"kind": "attachment", "ref_id": image_id, "caption": IMAGE_CAPTION}]
    return spec


def evidence(seeded: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"lesson_id": seeded["lessons"][0], "quote": QUOTE_THREE},
        {"lesson_id": seeded["lessons"][1], "quote": QUOTE_THREE},
        {"lesson_id": seeded["rejected"], "quote": QUOTE_TWO},
    ]


def version_id(stack: Stack, version: int) -> int:
    rows = stack.query(
        "SELECT v.id FROM skill_versions v JOIN skills s ON s.id = v.skill_id"
        " WHERE s.name = ? AND v.version = ?",
        SKILL_NAME,
        version,
    )
    assert rows, f"no {SKILL_NAME} v{version} yet"
    return int(rows[0][0])


def skill_id(stack: Stack) -> str:
    return str(stack.query("SELECT id FROM skills WHERE name = ?", SKILL_NAME)[0][0])


def script_first_build(stack: Stack, seeded: dict[str, Any], image_id: str) -> None:
    cited = evidence(seeded)

    def tune(_body: Any) -> Reply:
        return _call(
            "propose_skill_edit",
            skill_id=skill_id(stack),
            spec=skill_spec(3, with_name=False, image_id=image_id),
            change_summary="Raise balance_min_touches from 2 to 3: the two-touch range was "
            "drawn although the user rejected it.",
            evidence=cited,
        )

    stack.fake.queue(
        _call("list_lessons", limit=20),
        _calls(
            ("get_lesson", {"lesson_id": seeded["lessons"][0]}),
            ("get_lesson", {"lesson_id": seeded["rejected"]}),
        ),
        _calls(("list_existing_knowledge", {}), ("list_skills", {}), ("list_skill_drafts", {})),
        _call(
            "draft_skill",
            spec=skill_spec(2, with_name=True, image_id=image_id),
            evidence=cited,
            change_summary="Drafted from three weekly balance lessons.",
        ),
        lambda _body: _call("run_replay", skill_version_id=version_id(stack, 1)),
        tune,
        lambda _body: _call("run_replay", skill_version_id=version_id(stack, 2)),
    )
    # The summary streams slowly, so the draft card is on the page while the
    # run is still going.
    # In Markdown, as models write it: the page shows it without the markers.
    words = FIRST_SUMMARY.replace("Weekly balance zones", "**Weekly balance zones**").split(" ")
    stack.fake.queue(Slow(text(*[w + " " for w in words]), delay=0.12))  # type: ignore[arg-type]


def script_second_build(stack: Stack, seeded: dict[str, Any]) -> None:
    def edit(_body: Any) -> Reply:
        return _call(
            "propose_skill_edit",
            skill_id=skill_id(stack),
            spec=skill_spec(5, with_name=False),
            change_summary="Require five touches on each edge for a stricter balance zone.",
            evidence=evidence(seeded)[:1],
        )

    stack.fake.queue(
        _call("list_skills"),
        edit,
        lambda _body: _call("run_replay", skill_version_id=version_id(stack, 3)),
        text(SECOND_SUMMARY),
    )


def run_build(ui: UI, drafts: int) -> None:
    """Press "Build skills from recent learnings" and wait for the run to end."""
    page = ui.page
    ui.goto("/skills")
    page.click("#build-start")
    page.wait_for_function("() => !document.getElementById('build-start').disabled", timeout=40_000)
    page.wait_for_function(
        "(n) => document.querySelectorAll('#build-replays li').length >= n", arg=drafts
    )
    ui.capture()


# Scripted Analyst turns.


@dataclass
class Seen:
    block: str = ""
    tools: set[str] = field(default_factory=set)
    zones: dict[str, Any] = field(default_factory=dict)
    instructions: str = ""
    images: int = 0


def analyst_turn(ui: UI, *, follow: bool, cite_version: int | None) -> tuple[Any, Seen]:
    from tests.fakes.fake_responses import input_images

    seen = Seen()
    stack = ui.stack

    def look(body: dict[str, Any]) -> Reply:
        seen.block = skills_block(body)
        seen.tools = tool_names(body)
        seen.images = len(input_images(body))
        if follow:
            return _call("get_skill_instructions", skill_name=SKILL_NAME)
        return _call("detect_balance_zones")

    def zones(body: dict[str, Any]) -> Reply:
        seen.instructions = "\n".join(tool_outputs(body))
        return _call("detect_balance_zones")

    def brief(body: dict[str, Any]) -> Reply:
        result = last_result(body, "detect_balance_zones")
        seen.zones = result
        applied = (
            f"- Skill '{SKILL_NAME}' v{cite_version}\n" if cite_version is not None else "None.\n"
        )
        answer = (
            "## Facts\n"
            f"- Balance zones were read on {SYMBOL} NSE W [{result['result_id']}].\n"
            "## Interpretation\n"
            "Price rotates inside the weekly range.\nConfidence: medium\n"
            "## Drawings proposed\n"
            "None.\n"
            "## Applied\n"
            f"{applied}"
            "## Note\n"
            "Not financial advice.\n"
        )
        return text(*[answer[i : i + 40] for i in range(0, len(answer), 40)])

    if follow:
        stack.fake.queue(look, zones, brief)  # type: ignore[arg-type]
    else:
        stack.fake.queue(look, brief)  # type: ignore[arg-type]
    open_chart(ui, "W")
    ui.page.click("#chat-new")
    msg = send(ui, QUESTION)
    wait_finished(ui, timeout=40_000)
    ui.capture()
    return msg, seen


def last_answer(stack: Stack) -> tuple[str, dict[str, Any], dict[str, Any]]:
    (message_id, applied, trace) = stack.query(
        "SELECT id, applied, context_trace FROM chat_messages WHERE role = 'assistant'"
        " ORDER BY created_at DESC"
    )[0]
    return message_id, json.loads(applied or "{}"), json.loads(trace or "{}")


def open_detail(ui: UI, query: str = "") -> None:
    ui.goto(f"/skills/{skill_id(ui.stack)}{query}")
    ui.page.wait_for_selector("[data-testid=skill-detail]")


def approve(ui: UI, version: int) -> Any:
    page = ui.page
    page.click(f"#version-{version} [data-approve-details] summary")
    panel = page.locator(f"#version-{version} [data-testid=approve-panel]")
    panel.wait_for()
    return panel


# Shared between the tests of this module (they run in file order).
STATE: dict[str, Any] = {}


def test_a_build_skills_from_recent_learnings(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    refresh_models(ui)
    set_role_model(ui, "analyst", PLAN_VISION)
    set_role_model(ui, "skill_builder", PLAN_VISION)
    seeded = seed_learnings(stack)
    ui.goto("/skills")
    image_id = attach_image_to_lesson(ui, seeded["lessons"][0])
    STATE.update(seeded=seeded, image_id=image_id)
    script_first_build(stack, seeded, image_id)
    first_request = len(stack.fake.bodies())

    ui.goto("/skills")
    page.click("#build-start")
    # Live: the draft card is rendered while the run is still running.
    page.wait_for_function(
        "() => document.querySelector('#build-drafts .card[data-skill-id]')"
        " && !document.getElementById('build-stop').classList.contains('hidden')"
    )
    ui.shot("01-build-live")
    page.wait_for_function("() => !document.getElementById('build-start').disabled", timeout=40_000)
    page.wait_for_function(
        "() => document.querySelectorAll('#build-replays li').length === 2"
        " && /100%/.test(document.getElementById('build-replays').textContent)"
    )
    ui.capture()
    replays = page.locator("#build-replays li").all_inner_texts()
    assert "75%" in replays[0] and "100%" in replays[1], replays
    # v1 was this run's own intermediate draft, never approved: it is no baseline for v2.
    assert "75%" not in replays[1], replays
    log = page.locator("#build-log").inner_text()
    assert FIRST_SUMMARY in log and "**" not in log, log
    # The library list is re-rendered with the new skill (it said "No skills yet"),
    # and the drafts area keeps a note instead of a second copy of the card.
    page.wait_for_function(
        "() => document.querySelector('#skill-list .card[data-skill-id]')"
        " && !document.querySelector('#build-drafts .card[data-skill-id]')"
    )
    assert page.locator("[data-testid=skills-empty]").count() == 0
    assert page.locator("[data-testid=skill-count]").inner_text() == "1 of 1 skill"
    assert "new skill drafted" in page.locator("#build-drafts").inner_text()
    runs_text = page.locator("#builder-runs").inner_text()
    assert "**" not in runs_text, runs_text
    ui.shot("02-build-done")

    # What reached the model: the Skill-builder's own tools only.
    bodies = stack.fake.bodies()[first_request:]
    assert "You are the Skill-builder agent" in str(bodies[0].get("instructions", ""))
    assert tool_names(bodies[0]) == {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "list_skills",
        "get_skill",
        "list_skill_drafts",
        "draft_skill",
        "propose_skill_edit",
        "run_replay",
    }
    outputs = "\n".join(o for body in bodies for o in tool_outputs(body))
    assert BP_TITLE in outputs  # the approved best practice was read
    assert DRAFT_PROPOSAL_TITLE in outputs  # and the pending skill_draft proposal

    # Stored: two versions of one skill, nothing active, both replayed; the run's
    # tuned v2 replaced its own v1, which is closed so it cannot be approved later.
    sid = skill_id(stack)
    STATE["skill_id"] = sid
    (current,) = stack.query("SELECT current_version FROM skills WHERE id = ?", sid)[0]
    assert current is None
    versions = stack.query(
        "SELECT version, status, tool_params, source FROM skill_versions WHERE skill_id = ?"
        " ORDER BY version",
        sid,
    )
    assert [(v[0], v[1], json.loads(v[2]), v[3]) for v in versions] == [
        (1, "rejected", {"balance_min_touches": 2}, "agent"),
        (2, "testing", {"balance_min_touches": 3}, "agent"),
    ]
    runs = stack.query(
        "SELECT v.version, r.status, r.pass_rate, r.previous_pass_rate, r.lessons_matched"
        " FROM skill_test_runs r JOIN skill_versions v ON v.id = r.skill_version_id"
        " WHERE v.skill_id = ? ORDER BY r.started_at",
        sid,
    )
    assert runs == [(1, "finished", 0.75, None, 4), (2, "finished", 1.0, None, 4)]
    (reason,) = stack.query(
        "SELECT decision_reason FROM skill_versions WHERE skill_id = ? AND version = 1", sid
    )[0]
    assert reason == "replaced by v2 in the same builder run"
    (run_status,) = stack.query("SELECT status FROM skill_builder_runs ORDER BY started_at DESC")[0]
    assert run_status == "complete"


def test_b_detail_diff_examples_results_and_approve(ui: UI, stack: Stack) -> None:
    page = ui.page
    open_detail(ui, "?from=1&to=2")
    page.wait_for_selector("[data-testid=diff-summary]")
    summary = page.locator("[data-testid=diff-summary]").inner_text()
    assert "v1 to v2" in summary and "tool parameters" in summary, summary
    added = " ".join(page.locator("#diff-output [data-op=add]").all_inner_texts())
    assert "balance_min_touches" in added and "3" in added, added

    # Examples: the cited lessons, and the lesson image through the attachment route.
    examples = page.locator("#version-2 [data-testid=version-examples]")
    assert examples.locator("[data-example-kind=lesson]").count() == 3
    image = examples.locator("[data-example-kind=attachment] img")
    assert image.count() == 1
    assert image.get_attribute("alt") == IMAGE_CAPTION
    page.wait_for_function(
        "() => { const i = document.querySelector('#version-2 [data-example-kind=attachment] img');"
        " return i && i.complete && i.naturalWidth > 0; }"
    )

    # Per-lesson replay results: v2 passes all four, v1 fails the rejected range.
    v2 = page.locator("#version-2 [data-testid=test-run]").first
    assert "Pass rate 100%" in v2.inner_text() and "previous version" not in v2.inner_text()
    rows = v2.locator("[data-testid=run-results] tbody tr")
    assert rows.count() == 4
    assert set(rows.evaluate_all("rs => rs.map(r => r.dataset.resultOutcome)")) == {"passed"}
    assert "0.5 ATR on price" in v2.locator("[data-testid=run-tolerance]").inner_text()
    v1 = page.locator("#version-1 [data-testid=test-run]").first
    outcomes = v1.locator("[data-testid=run-results] tbody tr").evaluate_all(
        "rs => rs.map(r => r.dataset.resultOutcome)"
    )
    assert sorted(outcomes) == ["failed", "passed", "passed", "passed"], outcomes
    assert "Not balance yet" in v1.locator("tr[data-result-outcome=failed]").inner_text()
    ui.shot("03-detail-replay")

    # Approve v2: no warning, it becomes current; the skill is enabled.
    panel = approve(ui, 2)
    assert panel.locator("[data-testid=approve-low-warning]").count() == 0
    assert panel.locator("[data-testid=approve-worse-warning]").count() == 0
    assert "100%" in panel.locator("[data-testid=approve-pass-rate]").inner_text()
    panel.locator("[data-action=approve]").click()
    page.wait_for_selector("#version-2 [data-testid=is-current]")
    switch = page.locator("[data-testid=skill-detail] [data-action=toggle-skill]")
    assert switch.get_attribute("aria-checked") == "true"
    ui.shot("04-approved")
    (current, enabled) = stack.query(
        "SELECT current_version, enabled FROM skills WHERE id = ?", STATE["skill_id"]
    )[0]
    assert (current, bool(enabled)) == (2, True)
    statuses = stack.query(
        "SELECT version, status FROM skill_versions WHERE skill_id = ? ORDER BY version",
        STATE["skill_id"],
    )
    assert statuses == [(1, "rejected"), (2, "approved")]
    # Approving exported the bundle to data/skills/<name>/SKILL.md.
    assert (stack.data_dir / "data" / "skills" / SKILL_NAME / "SKILL.md").is_file()


def test_c_analysis_applies_and_cites_the_skill(ui: UI, stack: Stack) -> None:
    msg, seen = analyst_turn(ui, follow=True, cite_version=2)

    # The fake Analyst received the skill in its context, and the safe skill tools.
    assert f"Skill [S1] '{SKILL_TITLE}' v2 (skill_name: {SKILL_NAME})" in seen.block, seen.block
    assert {"get_skill_instructions", "get_skill_reference"} <= seen.tools
    assert "get_skill_script" not in seen.tools
    # A vision model also got the skill's example image (a few-shot example).
    assert seen.images >= 1
    assert f"following Skill '{SKILL_TITLE}' v2" in seen.instructions

    # Its analysis tool call used the skill's parameters (what the fake received).
    zones = seen.zones["data"]
    assert zones["params"]["balance_min_touches"] == 3
    assert zones["skill"]["skill_id"] == STATE["skill_id"]
    assert zones["skill"]["version"] == 2
    assert zones["skill"]["params"] == {"balance_min_touches": 3}

    cited = msg.locator(".chat-brief-applied").inner_text()
    assert f"Skill '{SKILL_NAME}' v2" in cited
    msg.locator("[data-slot=body]").screenshot(path=str(stack.shots / "phase8-05-brief-cites.png"))
    ui.shot("05-analysis")

    message_id, applied, trace = last_answer(stack)
    (skill,) = applied["skills"]
    assert (skill["id"], skill["name"], skill["version"]) == (STATE["skill_id"], SKILL_NAME, 2)
    assert skill["followed"] is True and skill["cited"] is True
    assert skill["params"] == {"balance_min_touches": 3}
    assert trace["skills"]["followed"] == [{"id": STATE["skill_id"], "version": 2}]
    # Turn-scoped: the saved preferences were not changed by the skill.
    prefs = stack.query("SELECT value_json FROM app_settings WHERE key = 'analysis_prefs'")
    assert not prefs or json.loads(prefs[0][0]).get("balance_min_touches", 2) == 2
    assert stack.query("SELECT 1 FROM turn_metrics WHERE message_id = ?", message_id)


def test_d_worse_edit_warns_then_rollback(ui: UI, stack: Stack) -> None:
    page = ui.page
    script_second_build(stack, STATE["seeded"])
    run_build(ui, 1)
    replays = page.locator("#build-replays li").all_inner_texts()
    assert "25%" in replays[0] and "100%" in replays[0], replays
    ui.shot("06-second-build")

    open_detail(ui, "?from=2&to=3")
    page.wait_for_selector("[data-testid=diff-summary]")
    assert "v2 to v3" in page.locator("[data-testid=diff-summary]").inner_text()
    panel = approve(ui, 3)
    assert panel.locator("[data-testid=approve-low-warning]").is_visible()
    worse = panel.locator("[data-testid=approve-worse-warning]")
    assert worse.is_visible() and "-75 points" in worse.inner_text()
    ui.shot("07-approve-warning")
    panel.locator("[data-action=approve]").click()
    page.wait_for_selector("#version-3 [data-testid=is-current]")

    # Roll back to v2 through the confirmation dialog.
    page.click("[data-action=rollback][data-version='2']")
    confirm_modal(page, "Roll back to v2")
    page.wait_for_selector("#version-2 [data-testid=is-current]")
    ui.shot("08-rolled-back")
    statuses = dict(
        stack.query(
            "SELECT version, status FROM skill_versions WHERE skill_id = ?", STATE["skill_id"]
        )
    )
    assert statuses[2] == "approved" and statuses[3] in {"approved", "superseded"}
    assert stack.query("SELECT current_version FROM skills WHERE id = ?", STATE["skill_id"]) == [
        (2,)
    ]

    # The Analyst uses v2 again.
    _msg, seen = analyst_turn(ui, follow=True, cite_version=2)
    assert f"Skill [S1] '{SKILL_TITLE}' v2" in seen.block
    assert seen.zones["data"]["params"]["balance_min_touches"] == 3
    assert seen.zones["data"]["skill"]["version"] == 2
    _id, applied, _trace = last_answer(stack)
    assert [(s["version"], s["cited"]) for s in applied["skills"]] == [(2, True)]


def test_e_disabled_skill_no_longer_applies(ui: UI, stack: Stack) -> None:
    page = ui.page
    open_detail(ui)
    switch = page.locator("[data-testid=skill-detail] [data-action=toggle-skill]")
    switch.click()
    confirm_modal(page, "Disable skill")
    page.wait_for_selector(
        "[data-testid=skill-detail] [data-action=toggle-skill][aria-checked=false]"
    )
    assert stack.query("SELECT enabled FROM skills WHERE id = ?", STATE["skill_id"]) == [(0,)]
    ui.shot("09-disabled")

    _msg, seen = analyst_turn(ui, follow=False, cite_version=None)
    assert seen.block == ""
    assert not seen.tools & {"get_skill_instructions", "get_skill_reference", "get_skill_script"}
    assert seen.zones["data"]["params"]["balance_min_touches"] == 2
    assert "skill" not in seen.zones["data"]
    _id, applied, _trace = last_answer(stack)
    assert applied.get("skills") == []


def _download(ui: UI, path: str) -> bytes:
    b64 = ui.page.evaluate(
        """async (path) => {
          const r = await fetch(path, { credentials: 'same-origin' });
          if (!r.ok) return null;
          const bytes = new Uint8Array(await r.arrayBuffer());
          let s = ''; for (const b of bytes) s += String.fromCharCode(b);
          return btoa(s);
        }""",
        path,
    )
    assert b64, f"download of {path} failed"
    return base64.b64decode(b64)


def _bad_zip(entries: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def test_f_export_and_refused_imports(ui: UI, stack: Stack, tmp_path: Path) -> None:
    from agno.skills.validator import validate_skill_directory

    page = ui.page
    open_detail(ui)
    href = page.locator("[data-testid=export-link]").get_attribute("href")
    assert href == f"/api/skills/{STATE['skill_id']}/export"
    with page.expect_download() as info:
        page.click("[data-testid=export-link]")
    download = info.value
    saved = tmp_path / "export.zip"
    download.save_as(str(saved))
    data = saved.read_bytes()
    assert data == _download(ui, href)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        assert f"{SKILL_NAME}/SKILL.md" in names
        assert not any("/scripts/" in n or n.startswith("scripts/") for n in names), names
        assert not any(n.endswith((".py", ".sh", ".ps1", ".bat", ".exe")) for n in names)
        archive.extractall(tmp_path / "bundle")
    skill_dir = tmp_path / "bundle" / SKILL_NAME
    assert validate_skill_directory(skill_dir) == []
    skill_md = (skill_dir / "SKILL.md").read_text("utf-8")
    assert "balance_min_touches" in skill_md and SKILL_TITLE in skill_md

    # Refused imports: a scripts/ folder, and a path that climbs out of the bundle.
    good_md = skill_md
    bad = {
        "scripts": _bad_zip(
            {f"{SKILL_NAME}/SKILL.md": good_md, f"{SKILL_NAME}/scripts/run.py": "print(1)\n"}
        ),
        "traversal": _bad_zip(
            {f"{SKILL_NAME}/SKILL.md": good_md, f"{SKILL_NAME}/../../evil.md": "x\n"}
        ),
    }
    before = stack.query("SELECT count(*) FROM skill_versions")[0][0]
    ui.expected.append(REFUSED_LOAD)
    for label, blob in bad.items():
        path = tmp_path / f"{label}.zip"
        path.write_bytes(blob)
        ui.goto("/skills")
        page.set_input_files("#import-file", str(path))
        page.click("#import-form button[type=submit]")
        confirm_modal(page, "Import skill")
        page.wait_for_function(
            "() => (document.getElementById('import-file-error')?.textContent || '').trim()"
        )
        message = page.locator("#import-file-error").inner_text().lower()
        assert ("script" in message) if label == "scripts" else ("path" in message), message
        ui.shot(f"10-import-refused-{label}")
    assert stack.query("SELECT count(*) FROM skill_versions")[0][0] == before
    assert not (stack.data_dir / "evil.md").exists()


def test_g_skill_draft_proposal_becomes_a_skill(ui: UI, stack: Stack) -> None:
    page = ui.page
    proposal_id = STATE["seeded"]["proposal_id"]
    ui.goto("/learning?tab=proposals")
    page.wait_for_selector("#learning-tabs[data-ready='1']")
    card = page.locator(f"article[data-proposal-id='{proposal_id}']")
    card.locator("[data-action=to-skill]").click()
    page.wait_for_selector(f"article[data-proposal-id='{proposal_id}'] [data-testid=to-skill-done]")
    ui.shot("11-proposal-to-skill")
    (status, ref) = stack.query(
        "SELECT status, result_ref FROM proposals WHERE id = ?", proposal_id
    )[0]
    ref = json.loads(ref)
    assert status == "approved" and ref["activated"] is False
    (name, current) = stack.query(
        "SELECT name, current_version FROM skills WHERE id = ?", ref["skill_id"]
    )[0]
    assert (name, current) == ("daily-ema-trend", None)
    (source_proposal,) = stack.query(
        "SELECT source_proposal_id FROM skill_versions WHERE skill_id = ?", ref["skill_id"]
    )[0]
    assert source_proposal == proposal_id
    page.locator(f"article[data-proposal-id='{proposal_id}'] [data-testid=to-skill-done] a").click()
    page.wait_for_selector("[data-testid=skill-detail]")
    assert DRAFT_PROPOSAL_TITLE in page.locator("[data-testid=skill-title]").inner_text()
    ui.shot("12-draft-from-proposal")


def test_h_replay_never_called_openalgo_and_no_secret_leaked(stack: Stack) -> None:
    # The lesson symbol exists only in the cache: every OpenAlgo history call
    # is audited in fetch_log, and replay made none for it.
    assert stack.query("SELECT count(*) FROM fetch_log WHERE symbol = ?", wb.SYMBOL) == [(0,)]
    assert stack.query("SELECT count(*) FROM ohlcv_bars WHERE symbol = ?", wb.SYMBOL) == [
        (STATE["seeded"]["cached_rows"],)
    ]
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")

    issuer = stack.issuer
    with issuer.lock:
        minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    assert minted
    pages = "\n".join(stack.seen)
    assert SKILL_TITLE in pages  # the capture really saw the Skills pages
    for value in minted:
        assert value not in pages and value not in logs
    assert FAKE_API_KEY not in pages and FAKE_API_KEY not in logs
    bodies = json.dumps(stack.fake.bodies())
    for value in minted:
        assert value not in bodies
    assert FAKE_API_KEY not in bodies
