"""The shared confirmation modal and the new settings tabs in headless Chromium.

Opt in with ``uv run pytest -m browser tests/browser/test_modal_browser.py``.
The session fixture fails a test on any console error and on any native
alert, confirm or prompt dialog, so these also prove none is used.

- hx-confirm on a button (a settings reset) and on a form (delete the
  OpenAlgo key) opens the in-page modal; the request runs only after
  Confirm; Cancel and Esc send nothing; focus returns to the button.
- The modal follows the dark theme.
- The Agents and Analysis tabs show the current values, refuse an out of
  range value with a field error, save, and reset to the defaults.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.conftest import NATIVE_DIALOGS, AppServer, Session, cancel_modal, confirm_modal
from tests.fixtures.fake_openalgo import FAKE_API_KEY

pytestmark = pytest.mark.browser

MODAL = "dialog#app-modal"


def _requests_to(page: Any, suffix: str) -> list[str]:
    seen: list[str] = []
    page.on("request", lambda r: seen.append(r.url) if r.url.endswith(suffix) else None)
    return seen


def _save_tool_calls(page: Any, value: str) -> None:
    page.fill("#agents-max_tool_calls", value)
    page.click("#agents-panel button[type=submit]:has-text('Save')")


def test_reset_asks_in_the_modal_and_only_confirm_sends(session: Session) -> None:
    page: Any = session.page
    page.goto(session.server.base_url + "/settings?tab=agents")
    assert page.input_value("#agents-max_tool_calls") == "30"
    _save_tool_calls(page, "12")
    page.wait_for_selector("text=Analyst and Research limits saved.")
    assert page.input_value("#agents-max_tool_calls") == "12"

    resets = _requests_to(page, "/settings/agents/reset")
    reset = page.locator("[data-testid=agents-reset]")

    # Esc: closed, nothing sent, focus back on the button.
    reset.click()
    modal = page.locator(f"{MODAL}[open]")
    modal.wait_for()
    title = modal.locator("#app-modal-title").inner_text()
    assert "Reset analyst and research limits to the defaults?" in title
    assert modal.locator("[data-modal-confirm]").inner_text().strip() == "Reset to defaults"
    focused = page.evaluate("() => document.activeElement.dataset.modalCancel !== undefined")
    assert focused, "focus starts on Cancel"
    page.keyboard.press("Escape")
    page.wait_for_selector(f"{MODAL}[open]", state="detached")
    assert page.evaluate("() => document.activeElement.dataset.testid") == "agents-reset"
    page.wait_for_timeout(300)
    assert resets == []
    assert page.input_value("#agents-max_tool_calls") == "12"

    # Tab stays inside the dialog.
    reset.click()
    page.locator(f"{MODAL}[open]").wait_for()
    for _ in range(3):
        page.keyboard.press("Tab")
        inside = page.evaluate("() => !!document.activeElement.closest('dialog#app-modal')")
        assert inside, "focus left the modal"

    # Cancel: closed, nothing sent.
    cancel_modal(page)
    assert page.evaluate("() => document.activeElement.dataset.testid") == "agents-reset"
    page.wait_for_timeout(300)
    assert resets == []

    # Confirm: the request runs and the defaults are back.
    reset.click()
    with page.expect_response(lambda r: r.url.endswith("/settings/agents/reset")) as info:
        confirm_modal(page, "Reset to defaults")
    assert info.value.status == 200
    page.wait_for_selector("text=Analyst and Research limits reset to the defaults.")
    assert page.input_value("#agents-max_tool_calls") == "30"
    assert len(resets) == 1


def test_form_hx_confirm_deletes_the_key_only_after_confirm(session: Session) -> None:
    page: Any = session.page
    page.goto(session.server.base_url + "/settings?tab=secrets")
    # The browser server starts with the fake OpenAlgo key stored (never a real one).
    delete = page.locator("#openalgo-panel button:has-text('Delete key')")
    assert delete.count() == 1

    deletes = _requests_to(page, "/settings/openalgo/key/delete")
    delete.click()
    modal = page.locator(f"{MODAL}[open]")
    modal.wait_for()
    assert modal.locator("#app-modal-title").inner_text() == "Delete the stored OpenAlgo API key?"
    assert "Market data fetches will stop" in modal.locator("#app-modal-body").inner_text()
    cancel_modal(page)
    page.wait_for_timeout(300)
    assert deletes == []
    assert delete.count() == 1

    delete.click()
    confirm_modal(page, "Delete key")
    page.wait_for_selector("text=OpenAlgo API key deleted.")
    assert len(deletes) == 1

    # Put the fake key back for the other tests of this session.
    page.fill("#api_key", FAKE_API_KEY)
    page.click("#openalgo-panel button[type=submit]:has-text('Save key')")
    page.wait_for_selector("text=OpenAlgo API key saved.")


def test_the_modal_follows_the_dark_theme(session: Session) -> None:
    page: Any = session.page
    page.goto(session.server.base_url + "/settings?tab=agents")
    page.locator("[data-testid=agents-reset]").click()
    page.locator(f"{MODAL}[open]").wait_for()
    light = page.evaluate(
        "() => getComputedStyle(document.getElementById('app-modal')).backgroundColor"
    )
    page.evaluate("() => document.documentElement.classList.add('dark')")
    dark = page.evaluate(
        "() => getComputedStyle(document.getElementById('app-modal')).backgroundColor"
    )
    assert light != dark
    assert light in ("rgb(255, 255, 255)", "rgba(255, 255, 255, 1)")
    session.shot("modal-dark")
    cancel_modal(page)


def test_analysis_tab_validates_saves_and_resets(session: Session) -> None:
    page: Any = session.page
    page.goto(session.server.base_url + "/settings?tab=analysis")
    page.wait_for_selector("[data-testid=analysis-settings]")
    page.wait_for_selector("[data-testid=replay-settings]")
    assert page.input_value("#analysis-balance_min_touches") == "2"
    assert page.input_value("#analysis-preferred_indicators") == (
        "ema(period=20), ema(period=50), rsi(period=14)"
    )

    # Out of range: a field error, nothing saved.
    page.fill("#analysis-balance_min_touches", "500")
    page.click("#analysis-panel button[type=submit]:has-text('Save')")
    page.wait_for_selector("#analysis-balance_min_touches-error")
    assert page.get_attribute("#analysis-balance_min_touches", "aria-invalid") == "true"
    session.console.expected.append("status of 400")

    page.fill("#analysis-balance_min_touches", "3")
    page.fill("#analysis-topdown_stack", "W, D")
    page.click("#analysis-panel button[type=submit]:has-text('Save')")
    page.wait_for_selector("text=Analysis preferences saved.")
    page.reload()
    assert page.input_value("#analysis-balance_min_touches") == "3"
    assert page.input_value("#analysis-topdown_stack") == "W, D"

    page.locator("[data-testid=analysis-reset]").click()
    confirm_modal(page, "Reset to defaults")
    page.wait_for_selector("text=Analysis preferences reset to the defaults.")
    assert page.input_value("#analysis-balance_min_touches") == "2"
    assert page.input_value("#analysis-topdown_stack") == ""


def test_the_suite_guard_records_any_native_dialog(app_server: AppServer, chromium: Any) -> None:
    """The shared browser's guard sees a native dialog on a page nobody registered a handler on."""
    context = chromium.new_context()
    seen = len(NATIVE_DIALOGS)
    try:
        page = context.new_page()
        page.goto(app_server.base_url + "/login")
        page.evaluate("() => window.confirm('guard probe')")
        assert NATIVE_DIALOGS[seen:] == ["native confirm dialog opened: guard probe"]
    finally:
        # Taken back out, so this deliberate probe does not fail the test.
        del NATIVE_DIALOGS[seen:]
        context.close()


@pytest.mark.parametrize("width", [1024, 1280])
def test_the_header_keeps_its_height_and_log_out_on_a_narrow_window(
    session: Session, width: int
) -> None:
    """Review fix: eleven nav links scroll sideways instead of wrapping or overflowing."""
    page: Any = session.page
    page.set_viewport_size({"width": width, "height": 800})
    try:
        page.goto(session.server.base_url + "/settings?tab=agents")
        header = page.locator("body > header").bounding_box()
        assert header is not None and header["height"] <= 50, header
        log_out = page.locator("[data-testid=account-box] button:has-text('Log out')")
        assert log_out.is_visible()
        box = log_out.bounding_box()
        assert box is not None and box["x"] + box["width"] <= width
        bottom = header["y"] + header["height"]
        assert box["y"] >= header["y"] and box["y"] + box["height"] <= bottom
        # Every link keeps its label on one line, and the nav can reach the last one.
        heights = page.eval_on_selector_all(
            "[data-testid=main-nav] a", "links => links.map(a => a.getBoundingClientRect().height)"
        )
        assert len(heights) == 11 and max(heights) < 40, heights
        page.locator("[data-testid=main-nav] a:has-text('Settings')").scroll_into_view_if_needed()
        assert page.locator("[data-testid=main-nav] a:has-text('Settings')").is_visible()
    finally:
        page.set_viewport_size({"width": 1600, "height": 1000})
