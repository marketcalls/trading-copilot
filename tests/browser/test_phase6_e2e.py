"""Phase 6 end to end: image attachments, vision, corrections, lessons, Teach mode.

The same stack as the Phase 5 chat test (tests/browser/test_chat_e2e.py): the
real app in a subprocess with the seeded fake OpenAlgo, the synthetic Sign in
with ChatGPT issuer and the fake Responses server, all on 127.0.0.1. The
scripted model's replies are functions of the request it receives: it checks
the input_image parts that really arrived, reads the attachment ids from the
"Attached images" context block, and builds its tool calls from the tool
results the app sent back (bars, the mapped candidates, created ids), so no
number in the script is guessed.

Covered, in the order a user would go:

(a) two PNGs by the file picker and one by paste, with captions, sent to a
    vision model: three input images reach the model, it records two levels
    and a zone, maps them to the chart, draws the candidates and records a
    lesson note; thumbnails, the lightbox, the "estimated from image" badge,
    accepting one drawing clears its badge, and the lesson holds the images,
    the agent's reading and the accept;
(b) the same with a model without vision (images attached by drag and
    drop): the warning with the one-click switch, the images stay on the
    message and nothing is sent as an image; after the switch, "Send again"
    sends them;
(c) "move the upper edge to <price>" makes the model call revise_annotation,
    the zone moves and the lesson records the instruction;
(d) a drag edit and the explanation in the next message become one lesson;
(e) Teach mode: a clarifying question and a note lesson with a title;
(f) refused uploads: an SVG, a renamed text file, an oversize file and too
    many files show clear errors (and the server refuses them on its own);
(g) the Lessons page: list, detail with images and diffs, edit the title
    and the explanation, mark important;
(h) attachment URLs redirect to login when logged out and are 404 for
    another user's attachment.

No console errors, no token or key in any page, response or log, and no
stored file path in any page. Opt in with
``uv run pytest -m browser tests/browser/test_phase6_e2e.py``; screenshots go
to COPILOT_BROWSER_SHOTS (default: a temp folder), named phase6-*.png.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from tests.browser.conftest import fail_on_native_dialogs
from tests.browser.helpers import (
    api,
    layer_annotations,
    open_workspace,
    screen_points,
    select_drawing,
)
from tests.browser.llm_server import PLAN_TOOLS_ONLY, PLAN_VISION
from tests.browser.test_chat_e2e import (
    SYMBOL,
    Stack,
    last_result,
    open_chart,
    refresh_models,
    set_analyst_model,
    sign_in,
    wait_finished,
)
from tests.browser.test_chat_e2e import stack as stack
from tests.fakes.fake_responses import Reply, input_images, text, tool_call
from tests.fixtures.fake_openalgo import FAKE_API_KEY

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")
from PIL import Image, ImageDraw  # noqa: E402  (after the opt-in skip)

TICK = 0.05
DRAG_SYMBOL = "HDFCBANK"
NOTE_TITLE = "Levels from my markup"
TEACH_TITLE = "Demand starts at the base candle"
EXPLANATION = "I moved the lower edge because the real base is the bottom of the wick cluster."


# Images: small marked-up "charts" drawn with Pillow, each with different bytes.


def markup_png(seed: int, width: int = 480, height: int = 300) -> bytes:
    """A chart-like picture with candles, two lines, a box and labels."""
    image = Image.new("RGB", (width, height), (250, 250, 248))
    draw = ImageDraw.Draw(image)
    for i in range(24):
        x = 20 + i * 18
        mid = 150 + int(40 * ((i * (seed + 3)) % 7 - 3) / 3)
        colour = (34, 139, 34) if (i + seed) % 2 else (200, 40, 40)
        draw.line([(x + 4, mid - 30), (x + 4, mid + 30)], fill=(60, 60, 60))
        draw.rectangle([x, mid - 15, x + 8, mid + 15], fill=colour)
    draw.line([(10, 70 + seed), (width - 10, 70 + seed)], fill=(30, 90, 220), width=3)
    draw.line([(10, 230 - seed), (width - 10, 230 - seed)], fill=(30, 90, 220), width=3)
    draw.rectangle([180, 120, 330, 180], outline=(240, 140, 0), width=3)
    draw.text((14, 52 + seed), f"R{seed}", fill=(30, 90, 220))
    draw.text((184, 104), "base", fill=(240, 140, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def file_payload(name: str, data: bytes, mime: str = "image/png") -> dict[str, Any]:
    return {"name": name, "mimeType": mime, "buffer": data}


# Reading the model's request.


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def attached_images(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of the "Attached images" context block the app sent the model."""
    for chunk in _strings(body):
        if "## Attached images" not in chunk:
            continue
        found = re.search(r"## Attached images.*?```json\n(.*?)\n```", chunk, re.S)
        if found:
            return list(json.loads(found.group(1)))
    return []


def recent_bars(body: dict[str, Any]) -> list[dict[str, Any]]:
    data = last_result(body, "get_ohlcv")["data"]
    bars = data.get("recent_bars") or data.get("bars") or []
    assert len(bars) >= 12, data
    return list(bars)


def created_ids(drawn: dict[str, Any]) -> list[str]:
    """Ids of the drawings a draw_annotations result created."""
    return [c["id"] if isinstance(c, dict) else str(c) for c in drawn["data"]["created"]]


def snap(price: float) -> float:
    return round(round(price / TICK) * TICK, 2)


@dataclass
class Plan:
    """What the scripted model saw and decided, for the assertions afterwards."""

    images_seen: list[int] = field(default_factory=list)
    attachment_ids: list[str] = field(default_factory=list)
    captions: list[str | None] = field(default_factory=list)
    markings: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    zone: dict[str, Any] = field(default_factory=dict)
    instructions: list[str] = field(default_factory=list)


def image_correction_turn(stack: Stack, plan: Plan) -> None:
    """Scenario (a): read, map, draw, record; then the three-step answer."""

    def look(body: dict[str, Any]) -> Reply:
        plan.images_seen.append(len(input_images(body)))
        entries = attached_images(body)
        plan.attachment_ids = [e["attachment_id"] for e in entries]
        plan.captions = [e.get("caption") for e in entries]
        return tool_call("get_ohlcv", bars=60)

    def record(body: dict[str, Any]) -> Reply:
        bars = recent_bars(body)
        level_a, level_b = bars[-15], bars[-6]
        span = bars[-12:-8]
        plan.markings = [
            {
                "kind": "level",
                "label": "Resistance R1",
                "price_est": snap(level_a["high"] - 0.4),
                "time_est": int(level_a["time"]),
                "confidence": "medium",
                "notes": "blue line near the top of the picture",
            },
            {
                "kind": "level",
                "label": "Support S1",
                "price_est": snap(level_b["low"] + 0.3),
                "time_est": int(level_b["time"]),
                "confidence": "high",
                "notes": "blue line near the bottom",
            },
            {
                "kind": "zone",
                "label": "Demand base",
                "price_range_est": [
                    snap(min(b["low"] for b in span)),
                    snap(max(b["high"] for b in span)),
                ],
                "time_range_est": [int(span[0]["time"]), int(span[-1]["time"])],
                "confidence": "medium",
                "notes": "orange box labelled base",
            },
        ]
        return tool_call(
            "record_image_markings",
            attachment_id=plan.attachment_ids[0],
            markings=plan.markings,
            summary="Two horizontal levels and a demand box drawn by hand.",
        )

    def draw(body: dict[str, Any]) -> Reply:
        mapped = last_result(body, "map_image_to_chart")
        assert mapped.get("ok", True), mapped
        plan.candidates = [c["candidate"] for c in mapped["data"]["candidates"]]
        assert len(plan.candidates) == 3, mapped
        ohlcv = last_result(body, "get_ohlcv")["result_id"]
        return tool_call("draw_annotations", annotations=plan.candidates, evidence=[ohlcv])

    def note(body: dict[str, Any]) -> Reply:
        drawn = last_result(body, "draw_annotations")
        plan.created = created_ids(drawn)
        assert len(plan.created) == 3 and not drawn["data"]["rejected"], drawn
        return tool_call(
            "record_lesson_note",
            title=NOTE_TITLE,
            text="The user marks resistance at the swing high, support at the last low "
            "and a demand base over the four-bar cluster.",
        )

    def answer(_body: dict[str, Any]) -> Reply:
        return text(
            "## What I see\n"
            "Two horizontal levels (R1 near the top, S1 near the bottom) and an orange box "
            "labelled base. Is the box meant as demand, or as a consolidation?\n"
            "## On the chart\n"
            f"I mapped them to {SYMBOL} D: the three drawings are proposed with prices "
            "estimated from the image; check them and accept the ones that match.\n"
            "## What I learned\n"
            f"Saved as the lesson '{NOTE_TITLE}'.\n"
            "## Note\nNot financial advice.\n"
        )

    def map_it(_body: dict[str, Any]) -> Reply:
        return tool_call(
            "map_image_to_chart",
            attachment_id=plan.attachment_ids[0],
            symbol=SYMBOL,
            exchange="NSE",
            timeframe="D",
        )

    stack.fake.queue(
        look,  # type: ignore[arg-type]
        record,  # type: ignore[arg-type]
        map_it,  # type: ignore[arg-type]
        draw,  # type: ignore[arg-type]
        note,  # type: ignore[arg-type]
        answer,  # type: ignore[arg-type]
    )


def propose_zone_turn(stack: Stack, plan: Plan, label: str) -> None:
    """A zone from real bars (tool prices), for the correction scenarios."""

    def draw(body: dict[str, Any]) -> Reply:
        bars = recent_bars(body)
        span = bars[-10:-4]
        high = max(b["high"] for b in span)
        low = min(b["low"] for b in span)
        plan.zone = {"high": high, "low": low, "start": span[0]["time"], "end": span[-1]["time"]}
        return tool_call(
            "draw_annotations",
            annotations=[
                {
                    "tool": "zone",
                    "semantic": "demand",
                    "label": label,
                    "points": [
                        {"time": span[0]["time"], "price": high},
                        {"time": span[-1]["time"], "price": low},
                    ],
                }
            ],
            evidence=[last_result(body, "get_ohlcv")["result_id"]],
        )

    def brief(body: dict[str, Any]) -> Reply:
        plan.created = created_ids(last_result(body, "draw_annotations"))
        return text(f"I proposed the zone '{label}' from the bars.\n\nNot financial advice.\n")

    stack.fake.queue(tool_call("get_ohlcv", bars=60), draw, brief)  # type: ignore[arg-type]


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
        self.page.screenshot(path=str(self.stack.shots / f"phase6-{name}.png"))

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


def new_chat(ui: UI, symbol: str = SYMBOL) -> None:
    if symbol == SYMBOL:
        open_chart(ui)
    else:
        # A chart of its own, so earlier drawings do not overlap the one dragged.
        open_workspace(ui.page, ui.stack.base_url, symbol, "D")
        ui.page.wait_for_selector("#chat-input")
    ui.page.click("#chat-new")
    # The chart snapshot is a separate image: off, so only attachments count.
    if ui.page.is_checked("#chat-image"):
        ui.page.uncheck("#chat-image")


def send(ui: UI, message: str) -> Any:
    before = ui.page.locator(".chat-msg-assistant").count()
    ui.page.fill("#chat-input", message)
    ui.page.press("#chat-input", "Enter")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
    )
    return ui.page.locator(".chat-msg-assistant").last


def wait_tiles_ready(ui: UI, count: int) -> None:
    ui.page.wait_for_function(
        "(n) => { const t = [...document.querySelectorAll('#chat-attachments [data-key]')];"
        " return t.length === n && t.every((e) => e.dataset.state === 'ready'); }",
        arg=count,
    )


def paste_image(ui: UI, name: str, data: bytes) -> None:
    """A Ctrl/Cmd+V of an image: a paste event whose clipboard holds a file."""
    ui.page.evaluate(
        """([name, b64]) => {
          const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
          const dt = new DataTransfer();
          dt.items.add(new File([bytes], name, { type: 'image/png' }));
          const input = document.getElementById('chat-input');
          input.focus();
          input.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true,
                                                            cancelable: true }));
        }""",
        [name, base64.b64encode(data).decode("ascii")],
    )


def drop_image(ui: UI, name: str, data: bytes) -> None:
    """Drag and drop of an image file onto the chat panel."""
    ui.page.evaluate(
        """([name, b64]) => {
          const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
          const dt = new DataTransfer();
          dt.items.add(new File([bytes], name, { type: 'image/png' }));
          const root = document.getElementById('chat-root');
          for (const type of ['dragenter', 'dragover', 'drop']) {
            root.dispatchEvent(new DragEvent(type, { dataTransfer: dt, bubbles: true,
                                                     cancelable: true }));
          }
        }""",
        [name, base64.b64encode(data).decode("ascii")],
    )


def last_user_thumbs(ui: UI) -> str:
    """A selector for the thumbnails of the newest user message."""
    ui.page.evaluate(
        "() => { const all = [...document.querySelectorAll('.chat-msg-user')];"
        " all.forEach((e) => e.removeAttribute('data-p6-last'));"
        " all.at(-1)?.setAttribute('data-p6-last', '1'); }"
    )
    return "[data-p6-last] img.chat-thumb"


def images_loaded(ui: UI, selector: str) -> list[dict[str, Any]]:
    """src and natural size of every image matching ``selector`` once loaded."""
    ui.page.wait_for_function(
        "(sel) => { const imgs = [...document.querySelectorAll(sel)];"
        " return imgs.length > 0 && imgs.every((i) => i.complete && i.naturalWidth > 0); }",
        arg=selector,
    )
    return list(
        ui.page.evaluate(
            "(sel) => [...document.querySelectorAll(sel)].map((i) =>"
            " ({src: i.getAttribute('src'), w: i.naturalWidth, h: i.naturalHeight}))",
            selector,
        )
    )


def estimated_badges(ui: UI) -> dict[str, bool]:
    items = ui.page.locator("[data-testid=annotation-item]")
    out: dict[str, bool] = {}
    for i in range(items.count()):
        item = items.nth(i)
        out[str(item.get_attribute("data-annotation-id"))] = (
            item.locator("[data-testid=annotation-estimated]").count() == 1
        )
    return out


def lessons_of(stack: Stack, agent_message_id: str) -> list[tuple[Any, ...]]:
    return stack.query(
        "SELECT id, title, explanation, teach, user_message_ids FROM lessons"
        " WHERE agent_message_id = ? ORDER BY created_at",
        agent_message_id,
    )


def items_of(stack: Stack, lesson_id: str) -> list[tuple[Any, ...]]:
    return stack.query(
        "SELECT kind, annotation_id, reason, diff FROM lesson_items WHERE lesson_id = ?"
        " ORDER BY id",
        lesson_id,
    )


# Shared between the tests of this module (they run in file order).
STATE: dict[str, Any] = {}


# (a)


def test_a_image_correction_with_a_vision_model(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    refresh_models(ui)
    set_analyst_model(ui, "")
    new_chat(ui)
    plan = Plan()
    STATE["plan_a"] = plan

    # Two images by the file picker, one by paste.
    page.set_input_files(
        "#chat-file",
        [
            file_payload("markup-one.png", markup_png(1)),
            file_payload("markup-two.png", markup_png(2)),
        ],
    )
    wait_tiles_ready(ui, 2)
    paste_image(ui, "image.png", markup_png(3))
    wait_tiles_ready(ui, 3)
    tiles = page.locator("#chat-attachments [data-key]")
    # Links are pre-filled from the chart on screen.
    assert tiles.nth(0).locator("[data-field=symbol]").input_value() == SYMBOL
    assert tiles.nth(0).locator("[data-field=timeframe]").input_value() == "D"
    assert "pasted-image" in tiles.nth(2).locator("[data-slot=name]").inner_text()
    captions = ["Levels from TradingView", "Second view", "Pasted close-up"]
    for i, caption in enumerate(captions):
        tiles.nth(i).locator("[data-field=caption]").fill(caption)
    composer_thumbs = images_loaded(ui, "#chat-attachments img.chat-thumb")
    assert all(re.fullmatch(r"/attachments/[0-9a-f-]{36}/thumb", t["src"]) for t in composer_thumbs)
    ui.shot("a1-composer-three-images")

    image_correction_turn(stack, plan)
    before = len(stack.fake.bodies())
    msg = send(ui, "Here is my markup from another platform: please correct your levels.")
    wait_finished(ui, timeout=45_000)
    ui.capture()

    # The model received the three images as input_image parts, with captions.
    assert plan.images_seen and plan.images_seen[0] == 3, plan.images_seen
    assert len(plan.attachment_ids) == 3
    assert plan.captions == captions
    sent_images = input_images(stack.fake.bodies()[before])
    for raw in sent_images:
        with Image.open(io.BytesIO(raw)) as picture:
            assert picture.size == (480, 300)
            assert not picture.info.get("exif")

    # Tool rows in order, all done.
    tools = msg.locator(".chat-tool")
    names = [tools.nth(i).locator(".chat-tool-name").inner_text() for i in range(tools.count())]
    assert names == [
        "get_ohlcv",
        "record_image_markings",
        "map_image_to_chart",
        "draw_annotations",
        "record_lesson_note",
    ], names
    states = [tools.nth(i).locator(".chat-tool-state").text_content() for i in range(tools.count())]
    assert states == ["done"] * len(names), states
    body_text = msg.locator("[data-slot=body]").inner_text()
    for heading in ("What I see", "On the chart", "What I learned"):
        assert heading in body_text
    assert "Is the box meant as demand" in body_text

    # The user bubble: three thumbnails through the authenticated route, and the state line.
    user = page.locator(".chat-msg-user").last
    thumbs = images_loaded(ui, last_user_thumbs(ui))
    assert [t["src"] for t in thumbs] == [f"/attachments/{i}/thumb" for i in plan.attachment_ids]
    assert "sent to the model" in user.locator("[data-slot=attach-state]").inner_text()
    assert user.locator("[data-slot=caption]").all_inner_texts() == captions

    # The lightbox: open, step, close.
    user.locator("[data-slot=zoom]").first.click()
    dialog = page.locator("dialog.chat-lightbox")
    dialog.wait_for()
    images_loaded(ui, "dialog.chat-lightbox img")
    assert (
        dialog.locator("img").get_attribute("src")
        == f"/attachments/{plan.attachment_ids[0]}/original"
    )
    assert "1 of 3" in dialog.inner_text()
    ui.shot("a2-lightbox")
    page.keyboard.press("ArrowRight")
    page.wait_for_function(
        "() => document.querySelector('dialog.chat-lightbox').textContent.includes('2 of 3')"
    )
    assert (
        dialog.locator("img").get_attribute("src")
        == f"/attachments/{plan.attachment_ids[1]}/original"
    )
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden")

    # The three drawings are proposed, labelled "estimated from image".
    page.wait_for_function(
        "(ids) => ids.every((id) => document.querySelector("
        "`[data-testid=annotation-item][data-annotation-id='${id}']`))",
        arg=plan.created,
    )
    badges = estimated_badges(ui)
    assert all(badges[i] for i in plan.created), badges
    stored = {a["id"]: a for a in layer_annotations(page) if a["id"] in plan.created}
    assert len(stored) == 3
    for annotation in stored.values():
        assert {p["price_source"] for p in annotation["points"]} == {"estimated_image"}
    chart_labels = page.evaluate(
        "(ids) => { const v = document.querySelector('[data-testid=ws-chart]').copilotView;"
        " return ids.map((id) => { const d = v.layer.draw.get(id);"
        " return d && d.text ? d.text.value : ''; }); }",
        plan.created,
    )
    assert any("estimated from image" in label for label in chart_labels), chart_labels
    ui.shot("a3-estimated-drawings")

    # Accept the zone from the panel: its badge goes, the others stay.
    zone_id = next(i for i, a in stored.items() if a["tool"] == "zone")
    item = page.locator(f"[data-testid=annotation-item][data-annotation-id='{zone_id}']")
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"{zone_id}/accept")) as info:
        item.locator("[data-testid=accept]").click()
    assert info.value.status == 200
    page.wait_for_function(
        "(id) => document.querySelector(`[data-annotation-id='${id}']`)"
        "?.getAttribute('data-status') === 'accepted'",
        arg=zone_id,
    )
    badges = estimated_badges(ui)
    assert badges[zone_id] is False
    assert all(badges[i] for i in plan.created if i != zone_id), badges
    ui.shot("a4-accepted-badge-cleared")

    # The lesson: the note, the three images with the agent's reading, and the accept.
    lesson_row = msg.locator(".chat-lessons [data-lesson-id]")
    lesson_row.wait_for()
    assert NOTE_TITLE in lesson_row.inner_text()
    lesson_id = str(lesson_row.get_attribute("data-lesson-id"))
    STATE["lesson_a"] = lesson_id
    kinds = [k for k, *_ in items_of(stack, lesson_id)]
    assert kinds.count("note") == 1 and kinds.count("accept") == 1, kinds
    status, detail = api(page, "GET", f"/api/lessons/{lesson_id}")
    assert status == 200, detail
    assert [a["attachment_id"] for a in detail["attachments"]] == plan.attachment_ids
    reading = detail["attachments"][0]["reading"]
    assert reading and [m["kind"] for m in reading["markings"]] == ["level", "level", "zone"]
    assert reading["model"].endswith(PLAN_VISION)
    accept = next(i for i in detail["items"] if i["kind"] == "accept")
    assert accept["annotation_id"] == zone_id and "diff_rows" in accept
    assert "path" not in json.dumps(detail).replace("diff_rows", "")
    ui.goto(f"/lessons/{lesson_id}")
    images_loaded(ui, "[data-testid=lesson-images] img")
    assert page.locator("[data-testid=lesson-images] figure").count() == 3
    assert "estimated from the image" in page.inner_text("[data-testid=lesson-images]")
    assert (
        "Accepted" in page.inner_text("[data-testid=lesson-items]")
        or page.locator("[data-item-kind=accept]").count() == 1
    )
    ui.shot("a5-lesson-with-images")

    # The trace: the answer names the model and the images it saw.
    (trace, slug, image_attached) = stack.query(
        "SELECT context_trace, model_slug, image_attached FROM chat_messages"
        " WHERE role = 'assistant' ORDER BY created_at DESC LIMIT 1"
    )[0]
    assert slug == PLAN_VISION and image_attached == 1
    assert json.loads(trace)["attachments"] == {"ids": plan.attachment_ids, "sent_to_model": True}


# (b)


def test_b_non_vision_model_keeps_the_images_and_offers_the_switch(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    set_analyst_model(ui, PLAN_TOOLS_ONLY)
    seen: list[int] = []

    def blind(body: dict[str, Any]) -> Reply:
        seen.append(len(input_images(body)))
        return text(
            "I cannot see images with this model; switch to a vision model to include them."
        )

    def sighted(body: dict[str, Any]) -> Reply:
        seen.append(len(input_images(body)))
        return text("Now I can see the marked level near the top of your picture.")

    try:
        new_chat(ui)
        drop_image(ui, "dropped.png", markup_png(7))
        wait_tiles_ready(ui, 1)
        note = page.inner_text("#chat-attach-note")
        assert "cannot see images" in note, note
        stack.fake.queue(blind)  # type: ignore[arg-type]
        msg = send(ui, "What level did I mark?")
        wait_finished(ui)
        callout = msg.locator(".chat-callout-warning[data-code=no_vision]")
        callout.wait_for()
        assert "kept with the message" in callout.inner_text()
        switch = callout.locator(f"button[data-switch-model='{PLAN_VISION}']")
        assert switch.count() == 1
        user = page.locator(".chat-msg-user").last
        images_loaded(ui, last_user_thumbs(ui))
        assert "not sent to the model" in user.locator("[data-slot=attach-state]").inner_text()
        assert seen == [0]  # nothing was sent as an image
        (first_id,) = stack.query("SELECT id FROM attachments WHERE original_name = 'dropped.png'")[
            0
        ]
        ui.shot("b1-no-vision-warning")

        # One click switches the Analyst, then the same images can be sent again.
        with page.expect_response(lambda r: r.url.endswith("/settings/models/override")) as info:
            switch.click()
        assert info.value.status == 200
        assert info.value.request.post_data_json == {
            "role": "analyst",
            "slug": PLAN_VISION,
            "provider": "chatgpt_plan",
        }
        again = callout.locator("button[data-resend]")
        again.wait_for()
        stack.fake.queue(sighted)  # type: ignore[arg-type]
        again.click()
        page.wait_for_function("() => document.querySelectorAll('.chat-msg-assistant').length >= 2")
        wait_finished(ui)
        assert seen == [0, 1]
        ui.shot("b2-sent-again-after-switch")
        # The first message keeps its image; the resend has its own copy.
        rows = stack.query(
            "SELECT a.id, m.id FROM attachments a JOIN chat_messages m ON m.id = a.message_id"
            " WHERE a.sha256 = (SELECT sha256 FROM attachments WHERE id = ?)"
            " ORDER BY a.created_at",
            first_id,
        )
        assert len(rows) == 2 and rows[0][0] == first_id and rows[0][1] != rows[1][1]
    finally:
        set_analyst_model(ui, "")


# (c)


def test_c_chat_correction_moves_the_zone(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui)
    plan = Plan()
    propose_zone_turn(stack, plan, "Chat demand")
    send(ui, "Mark the demand zone of the last swing.")
    wait_finished(ui)
    (zone_id,) = plan.created
    page.wait_for_selector(f"[data-testid=annotation-item][data-annotation-id='{zone_id}']")
    new_upper = snap(plan.zone["high"] + 5)
    instruction = f"Move the upper edge to {new_upper:.2f}, the wick top is the real supply line."

    def revise(_body: dict[str, Any]) -> Reply:
        return tool_call(
            "revise_annotation",
            annotation_id=zone_id,
            changes=[{"edge": "upper", "price": new_upper}],
        )

    stack.fake.queue(revise, text(f"Done: the upper edge is now at {new_upper:.2f}."))  # type: ignore[arg-type]
    msg = send(ui, instruction)
    wait_finished(ui)
    row = msg.locator(".chat-tool").first
    assert row.locator(".chat-tool-name").inner_text() == "revise_annotation"
    assert row.locator(".chat-tool-state").text_content() == "done"
    page.wait_for_function(
        "([id, price]) => { const v = document.querySelector('[data-testid=ws-chart]').copilotView;"
        " const a = v.layer.annotations.get(id);"
        " return a && Math.max(...a.points.map((p) => p.price)) === price; }",
        arg=[zone_id, new_upper],
    )
    lesson_row = msg.locator(".chat-lessons [data-lesson-id]")
    lesson_row.wait_for()
    lesson_id = str(lesson_row.get_attribute("data-lesson-id"))
    STATE["lesson_c"] = lesson_id
    ((kind, annotation_id, reason, diff),) = items_of(stack, lesson_id)
    assert (kind, annotation_id, reason) == ("chat_revision", zone_id, instruction)
    assert json.loads(diff)["via"] == "chat"
    (actor, event_reason) = stack.query(
        "SELECT actor, reason FROM annotation_events WHERE annotation_id = ? AND kind = 'edited'",
        zone_id,
    )[0]
    assert (actor, event_reason) == ("human", instruction)
    ui.shot("c1-chat-revision")


# (d)


def test_d_drag_edit_and_explanation_become_one_lesson(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui, DRAG_SYMBOL)
    plan = Plan()
    propose_zone_turn(stack, plan, "Drag demand")
    assert DRAG_SYMBOL != SYMBOL
    send(ui, "Where is the demand base?")
    wait_finished(ui)
    (zone_id,) = plan.created
    agent_message_id = stack.query(
        "SELECT id FROM chat_messages WHERE role = 'assistant' ORDER BY created_at DESC LIMIT 1"
    )[0][0]
    page.wait_for_function(
        "(id) => Boolean(document.querySelector('[data-testid=ws-chart]')"
        ".copilotView.layer.draw.get(id))",
        arg=zone_id,
    )
    zone = next(a for a in layer_annotations(page) if a["id"] == zone_id)
    select_drawing(page, zone)
    corners = screen_points(page, zone_id)
    low_index = 0 if corners[0]["y"] > corners[1]["y"] else 1
    start = corners[low_index]
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"{zone_id}/edit")) as info:
        page.mouse.move(start["x"], start["y"])
        page.mouse.down()
        page.mouse.move(start["x"], start["y"] + 20, steps=5)
        page.mouse.move(start["x"], start["y"] + 40, steps=5)
        page.mouse.up()
    assert info.value.status == 200, info.value.text()
    page.keyboard.press("Escape")
    ui.shot("d1-dragged")

    stack.fake.queue(text("Thanks: the base is the bottom of the wick cluster. Noted."))
    msg = send(ui, EXPLANATION)
    wait_finished(ui)
    lesson_row = msg.locator(".chat-lessons [data-lesson-id]")
    lesson_row.wait_for()
    lessons = lessons_of(stack, agent_message_id)
    assert len(lessons) == 1, lessons
    lesson_id, _title, explanation, _teach, user_ids = lessons[0]
    assert str(lesson_row.get_attribute("data-lesson-id")) == lesson_id
    assert "wick cluster" in (explanation or "")
    assert len(json.loads(user_ids)) == 1
    ((kind, annotation_id, _reason, diff),) = items_of(stack, lesson_id)
    assert (kind, annotation_id) == ("edit", zone_id)
    points = json.loads(diff)["points"]
    assert points[low_index]["delta_price"] < 0  # dragged down
    STATE["lesson_d"] = lesson_id
    ui.shot("d2-explanation-lesson")


# (e)


def test_e_teach_mode_asks_and_records_a_note(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui)
    page.click("#chat-teach")
    page.wait_for_selector("#chat-teach-banner:not([hidden])")
    assert page.get_attribute("#chat-teach", "aria-pressed") == "true"
    taught: list[str] = []

    def note(body: dict[str, Any]) -> Reply:
        taught.append(str(body.get("instructions") or ""))
        return tool_call(
            "record_lesson_note",
            title=TEACH_TITLE,
            text="A demand zone starts at the last down candle before the impulse up.",
        )

    stack.fake.queue(
        note,  # type: ignore[arg-type]
        text(
            f"Noted as '{TEACH_TITLE}'. One question so I apply it right: "
            "does a doji count as the last down candle?"
        ),
    )
    msg = send(ui, "In my method a demand zone starts at the last down candle before the impulse.")
    wait_finished(ui)
    assert taught and "Teach mode is on" in taught[0]
    assert "?" in msg.locator("[data-slot=body]").inner_text()
    lesson_row = msg.locator(".chat-lessons [data-lesson-id]")
    lesson_row.wait_for()
    assert TEACH_TITLE in lesson_row.inner_text()
    lesson_id = str(lesson_row.get_attribute("data-lesson-id"))
    (teach, title) = stack.query("SELECT teach, title FROM lessons WHERE id = ?", lesson_id)[0]
    assert (teach, title) == (1, TEACH_TITLE)
    assert [k for k, *_ in items_of(stack, lesson_id)] == ["note"]
    (mode,) = stack.query("SELECT teach_mode FROM chat_sessions ORDER BY created_at DESC LIMIT 1")[
        0
    ]
    assert mode == 1
    STATE["lesson_e"] = lesson_id
    ui.shot("e1-teach-mode")
    page.click("#chat-teach")
    page.wait_for_selector("#chat-teach-banner[hidden]", state="attached")


# (f)


def test_f_refused_uploads_show_clear_errors(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui)
    note = page.locator("#chat-attach-note")

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    page.set_input_files("#chat-file", [file_payload("chart.svg", svg, "image/svg+xml")])
    page.wait_for_function(
        "() => /SVG/i.test(document.getElementById('chat-attach-note').textContent)"
    )
    svg_message = note.inner_text()

    page.set_input_files(
        "#chat-file", [file_payload("notes.png", b"just some text, not an image\n")]
    )
    page.wait_for_function(
        "(old) => document.getElementById('chat-attach-note').textContent !== old", arg=svg_message
    )
    text_message = note.inner_text()
    assert "notes.png" in text_message, text_message

    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (11 * 1024 * 1024)
    page.set_input_files("#chat-file", [file_payload("huge.png", big)])
    page.wait_for_function(
        "(old) => document.getElementById('chat-attach-note').textContent !== old", arg=text_message
    )
    big_message = note.inner_text()
    assert "huge.png" in big_message and "MB" in big_message, big_message
    assert page.locator("#chat-attachments [data-key]").count() == 0
    ui.shot("f1-refused-file-types-and-size")

    # Distinct bytes (the width differs): the tray attaches the same image only once.
    seven = [file_payload(f"many-{i}.png", markup_png(20 + i, 60 + i, 40)) for i in range(7)]
    page.set_input_files("#chat-file", seven)
    page.wait_for_function(
        "() => /at most 6|6 images/i.test(document.getElementById('chat-attach-note').textContent)"
    )
    wait_tiles_ready(ui, 6)
    ui.shot("f2-too-many-files")
    messages = {"svg": svg_message, "text": text_message, "big": big_message}
    for key, message in messages.items():
        assert len(message) > 10, (key, message)

    # The server refuses the same files on its own (the browser check is a convenience).
    token = page.get_attribute('meta[name="csrf-token"]', "content")
    for name, data, mime, expected in (
        ("chart.svg", svg, "image/svg+xml", 415),
        ("notes.png", b"just some text, not an image\n", "image/png", 415),
        ("huge.png", big, "image/png", 413),
    ):
        response = page.request.post(
            stack.base_url + "/api/attachments",
            multipart={"files": {"name": name, "mimeType": mime, "buffer": data}},
            headers={"X-CSRF-Token": token or ""},
        )
        assert response.status == expected, (name, response.status, response.text())
        body = response.json()
        assert body["errors"] and body["errors"][0]["error"], body
    too_many = page.request.post(
        stack.base_url + "/api/attachments",
        multipart={"files": {"name": "x.png", "mimeType": "image/png", "buffer": markup_png(40)}},
        headers={"X-CSRF-Token": token or ""},
    )
    assert too_many.status == 201  # a single file is fine
    # Remove the tray's uploads (unsent: the server deletes them).
    for _ in range(6):
        page.locator("#chat-attachments [data-attach-remove]").first.click()
    page.wait_for_function("() => !document.querySelector('#chat-attachments [data-key]')")


# (g)


def test_g_lessons_page_lists_opens_and_edits(ui: UI, stack: Stack) -> None:
    page = ui.page
    ui.goto("/lessons")
    rows = page.locator("[data-testid=lesson-table] tbody tr[data-lesson-id]")
    ids = [rows.nth(i).get_attribute("data-lesson-id") for i in range(rows.count())]
    for key in ("lesson_a", "lesson_c", "lesson_d", "lesson_e"):
        assert STATE.get(key) in ids, (key, ids)
    ui.shot("g1-lessons-list")

    lesson_id = STATE["lesson_a"]
    page.click(f"tr[data-lesson-id='{lesson_id}'] a")
    page.wait_for_url(f"**/lessons/{lesson_id}")
    images_loaded(ui, "[data-testid=lesson-images] img")
    page.locator("[data-testid=lesson-image-link]").first.click()
    dialog = page.locator("dialog.chat-lightbox")
    dialog.wait_for()
    images_loaded(ui, "dialog.chat-lightbox img")
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden")

    page.fill("#lesson-title", "Levels from my TradingView markup")
    page.fill("#lesson-explanation", "Resistance sits at the swing high; the base is the cluster.")
    page.check("#lesson-form input[name=important]")
    page.locator("#lesson-form button[type=submit]").first.click()
    page.wait_for_selector("#lesson-form .badge-success")
    ui.capture()
    ui.goto(f"/lessons/{lesson_id}")
    assert page.input_value("#lesson-title") == "Levels from my TradingView markup"
    assert "the base is the cluster" in page.input_value("#lesson-explanation")
    assert page.is_checked("#lesson-form input[name=important]")
    ui.shot("g2-lesson-edited")

    # The drag lesson shows its diff table.
    ui.goto(f"/lessons/{STATE['lesson_d']}")
    assert page.locator("[data-item-kind=edit] table").count() >= 1
    assert "wick cluster" in page.input_value("#lesson-explanation")
    ui.shot("g3-drag-lesson-diff")

    ui.goto("/lessons?important=1")
    rows = page.locator("[data-testid=lesson-table] tbody tr[data-lesson-id]")
    assert [rows.nth(i).get_attribute("data-lesson-id") for i in range(rows.count())] == [lesson_id]
    assert "Important" in rows.first.inner_text()


# (h)


def test_h_attachment_urls_need_login_and_ownership(ui: UI, stack: Stack) -> None:
    page = ui.page
    (attachment_id,) = stack.query(
        "SELECT id FROM attachments WHERE message_id IS NOT NULL ORDER BY created_at LIMIT 1"
    )[0]
    # Logged in: served with the safe headers.
    for kind, mime in (("original", "image/png"), ("thumb", "image/jpeg")):
        response = page.request.get(f"{stack.base_url}/attachments/{attachment_id}/{kind}")
        assert response.status == 200
        headers = response.headers
        assert headers["content-type"] == mime
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["content-disposition"].startswith("inline")
        assert "private" in headers["cache-control"]
    # Logged out: redirected to the login page (an API path answers 401).
    with httpx.Client(base_url=stack.base_url, follow_redirects=False) as anonymous:
        for kind in ("original", "thumb", "llm"):
            response = anonymous.get(f"/attachments/{attachment_id}/{kind}")
            assert response.status_code in (303, 401), response.status_code
            if response.status_code == 303:
                assert response.headers["location"].startswith("/login")
            assert not response.headers.get("content-type", "").startswith("image/")
        api_response = anonymous.patch(f"/api/attachments/{attachment_id}", json={"caption": "x"})
        assert api_response.status_code in (401, 403)

    # Another user's attachment: a second user and a row of theirs, written straight to the
    # database (the app has one login; the row reuses stored files so only ownership differs).
    import sqlite3

    with contextlib.closing(sqlite3.connect(stack.db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, password_hash, created_at,"
            " failed_logins, session_epoch)"
            " VALUES (9001, 'other', 'x', '2026-12-01 00:00:00', 0, 0)"
        )
        conn.execute(
            "INSERT INTO attachments (id, user_id, path, thumbnail_path, llm_path, mime, width,"
            " height, bytes, sha256, created_at)"
            " SELECT '00000000-0000-4000-8000-00000000beef', 9001, path, thumbnail_path, llm_path,"
            " mime, width, height, bytes, sha256, created_at FROM attachments WHERE id = ?",
            (attachment_id,),
        )
        conn.commit()
    foreign = "00000000-0000-4000-8000-00000000beef"
    for kind in ("original", "thumb", "llm"):
        response = page.request.get(f"{stack.base_url}/attachments/{foreign}/{kind}")
        assert response.status == 404
    status, _ = api(page, "PATCH", f"/api/attachments/{foreign}", {"caption": "mine now"})
    assert status == 404
    status, _ = api(page, "DELETE", f"/api/attachments/{foreign}")
    assert status == 404
    # The PATCH and DELETE above were fetches from the page, so the browser
    # logged their 404s; those are the expected answers, not page errors.
    ui.errors[:] = [e for e in ui.errors if "status of 404" not in e]


def test_no_secret_or_stored_path_in_any_page_response_or_log(stack: Stack) -> None:
    issuer = stack.issuer
    with issuer.lock:
        minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    assert minted
    pages = "\n".join(stack.seen)
    assert "/attachments/" in pages
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")
    for value in minted:
        assert value not in pages and value not in logs
    assert FAKE_API_KEY not in pages and FAKE_API_KEY not in logs
    # Stored file names (uuid.ext, .thumb.jpg, .llm.png) never reach a page.
    for marker in (".thumb.jpg", ".llm.png", ".llm.jpg", str(stack.data_dir)):
        assert marker not in pages, marker
    assert not re.search(r"uploads[\\/]+\d{4}", pages)
    assert not re.search(r"[0-9a-f-]{36}\.(?:png|jpe?g|webp)", pages)
    # Bearers never reached the model either.
    bodies = json.dumps(stack.fake.bodies())
    for value in minted:
        assert value not in bodies
