"""Browser guards of the Phase 6 review fixes in the chat composer.

* a dropped PDF is refused with the file picker's message (it used to be
  ignored without a word);
* the same image pasted twice is attached once (matched by sha256), and the
  duplicate upload is deleted on the server;
* a caption or chart link that the server refuses stops the send: the tile
  shows the error, the tray stays, and the caption is stored on its own;
* a no_vision warning restored from history still offers "Send again with
  the images" after the one-click switch.

Same stack and fixtures as tests/browser/test_phase6_e2e.py. Opt in with
``uv run pytest -m browser tests/browser/test_phase6_review_fixes_browser.py``.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from tests.browser.llm_server import PLAN_TOOLS_ONLY, PLAN_VISION
from tests.browser.test_chat_e2e import Stack, set_analyst_model, sign_in, wait_finished
from tests.browser.test_chat_e2e import stack as stack
from tests.browser.test_phase6_e2e import (
    UI,
    images_loaded,
    last_user_thumbs,
    markup_png,
    new_chat,
    paste_image,
    send,
    wait_tiles_ready,
)
from tests.browser.test_phase6_e2e import ui as ui
from tests.fakes.fake_responses import Reply, input_images, text

pytestmark = pytest.mark.browser

pytest.importorskip("playwright.sync_api")


def drop_file(ui: UI, name: str, data: bytes, mime: str) -> None:
    ui.page.evaluate(
        """([name, b64, mime]) => {
          const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
          const dt = new DataTransfer();
          dt.items.add(new File([bytes], name, { type: mime }));
          const root = document.getElementById('chat-root');
          for (const type of ['dragenter', 'dragover', 'drop']) {
            root.dispatchEvent(new DragEvent(type, { dataTransfer: dt, bubbles: true,
                                                     cancelable: true }));
          }
        }""",
        [name, base64.b64encode(data).decode("ascii"), mime],
    )


def _forget_expected_http_errors(ui: UI, status: int) -> None:
    """Chromium logs a console error for every 4xx; the expected ones are not bugs."""
    ui.errors[:] = [e for e in ui.errors if f"status of {status}" not in e]


def test_r1_dropped_pdf_is_refused_and_a_pasted_duplicate_is_attached_once(
    ui: UI, stack: Stack
) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui)
    drop_file(ui, "report.pdf", b"%PDF-1.7\n1 0 obj\n", "application/pdf")
    page.wait_for_function(
        "() => /report\\.pdf: not a PNG, JPG, WEBP or HEIC image/"
        ".test(document.getElementById('chat-attach-note').textContent)"
    )
    assert page.locator("#chat-attachments [data-key]").count() == 0

    data = markup_png(91)
    paste_image(ui, "twice.png", data)
    wait_tiles_ready(ui, 1)
    with page.expect_response(
        lambda r: r.request.method == "DELETE" and "/api/attachments/" in r.url
    ) as deleted:
        paste_image(ui, "twice.png", data)
    assert deleted.value.status == 200
    wait_tiles_ready(ui, 1)
    rows = stack.query("SELECT id FROM attachments WHERE original_name = 'twice.png'")
    assert len(rows) == 1
    page.locator("#chat-attachments [data-attach-remove]").first.click()
    page.wait_for_function("() => !document.querySelector('#chat-attachments [data-key]')")


def test_r2_a_refused_link_stops_the_send_and_keeps_the_caption(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    new_chat(ui)
    paste_image(ui, "linked.png", markup_png(92))
    wait_tiles_ready(ui, 1)
    tile = page.locator("#chat-attachments [data-key]").first
    tile.locator("[data-field=caption]").fill("the base I meant")
    tile.locator("summary").click()
    tile.locator("[data-field=exchange]").fill("NOTANEXCHANGE")
    before = page.locator(".chat-msg-assistant").count()
    page.fill("#chat-input", "What do you see?")
    page.press("#chat-input", "Enter")
    error = tile.locator("[data-slot=error]")
    error.wait_for(state="visible")
    assert "Chart links not saved" in error.inner_text()
    # Nothing was sent: no new answer, the tray and the typed text stay.
    page.wait_for_timeout(300)
    assert page.locator(".chat-msg-assistant").count() == before
    assert page.locator("#chat-attachments [data-key]").count() == 1
    assert page.input_value("#chat-input") == "What do you see?"
    (caption,) = stack.query("SELECT caption FROM attachments WHERE original_name = 'linked.png'")[
        0
    ]
    assert caption == "the base I meant"
    # Fixing the link clears the error.
    tile.locator("[data-field=exchange]").fill("NSE")
    tile.locator("[data-field=exchange]").dispatch_event("change")
    error.wait_for(state="hidden")
    _forget_expected_http_errors(ui, 400)
    page.fill("#chat-input", "")
    page.locator("#chat-attachments [data-attach-remove]").first.click()
    page.wait_for_function("() => !document.querySelector('#chat-attachments [data-key]')")


def test_r3_restored_no_vision_warning_offers_send_again(ui: UI, stack: Stack) -> None:
    page = ui.page
    sign_in(ui)
    set_analyst_model(ui, PLAN_TOOLS_ONLY)
    seen: list[int] = []

    def blind(body: dict[str, Any]) -> Reply:
        seen.append(len(input_images(body)))
        return text("I cannot see images with this model.")

    def sighted(body: dict[str, Any]) -> Reply:
        seen.append(len(input_images(body)))
        return text("Now I can see your picture.")

    try:
        new_chat(ui)
        paste_image(ui, "restored.png", markup_png(93))
        wait_tiles_ready(ui, 1)
        stack.fake.queue(blind)  # type: ignore[arg-type]
        send(ui, "What did I mark?")
        wait_finished(ui)
        # Reload: the chat and its warning come back from history.
        page.reload()
        callout = page.locator(".chat-callout-warning[data-code=no_vision]").last
        callout.wait_for()
        # The chart snapshot toggle is back to its default: off, so only attachments count.
        if page.is_checked("#chat-image"):
            page.uncheck("#chat-image")
        images_loaded(ui, last_user_thumbs(ui))
        callout.locator(f"button[data-switch-model='{PLAN_VISION}']").click()
        again = callout.locator("button[data-resend]")
        again.wait_for()
        stack.fake.queue(sighted)  # type: ignore[arg-type]
        before = page.locator(".chat-msg-assistant").count()
        again.click()
        page.wait_for_function(
            "(n) => document.querySelectorAll('.chat-msg-assistant').length > n", arg=before
        )
        wait_finished(ui)
        assert seen == [0, 1]
    finally:
        set_analyst_model(ui, "")
