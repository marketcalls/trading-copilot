"""The Learning page in headless Chromium: modules load, tabs work by mouse and keyboard.

Opt in with ``uv run pytest -m browser tests/browser/test_learning_browser.py``.
The page must log no console error (the session fixture checks it).
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import Session

pytestmark = pytest.mark.browser


def _wait_focus(page: object, element_id: str) -> None:
    page.wait_for_function(  # type: ignore[attr-defined]
        "id => document.activeElement && document.activeElement.id === id",
        arg=element_id,
        polling=100,
    )


def _wait_ready(page: object) -> None:
    """htmx has processed the current tab strip (learning.js sets data-ready)."""
    page.wait_for_selector("#learning-tabs[data-ready='1']")  # type: ignore[attr-defined]


def _selected(page: object) -> str:
    return page.evaluate(  # type: ignore[attr-defined, no-any-return]
        "() => document.querySelector('[role=tab][aria-selected=true]').dataset.learningTab"
    )


def test_tabs_by_mouse_and_keyboard(session: Session) -> None:
    page = session.page
    base = session.server.base_url
    page.goto(base + "/learning")  # type: ignore[attr-defined]
    _wait_ready(page)
    assert _selected(page) == "proposals"
    assert page.locator("[data-testid=proposals-empty]").is_visible()  # type: ignore[attr-defined]

    # Mouse: the tab swaps in place and the address bar follows.
    page.click("#learning-tab-best-practices")  # type: ignore[attr-defined]
    page.wait_for_selector("[data-testid=learning-panel-best-practices]")  # type: ignore[attr-defined]
    _wait_ready(page)
    assert page.url.endswith("/learning?tab=best-practices")  # type: ignore[attr-defined]
    assert _selected(page) == "best-practices"

    # Keyboard: arrows move focus, Enter opens, focus stays on the tab strip.
    page.focus("#learning-tab-best-practices")  # type: ignore[attr-defined]
    page.keyboard.press("ArrowRight")  # type: ignore[attr-defined]
    focused = page.evaluate("() => document.activeElement.id")  # type: ignore[attr-defined]
    assert focused == "learning-tab-memories"
    page.keyboard.press("Enter")  # type: ignore[attr-defined]
    page.wait_for_selector("[data-testid=learning-panel-memories]")  # type: ignore[attr-defined]
    _wait_focus(page, "learning-tab-memories")
    _wait_ready(page)
    page.keyboard.press("End")  # type: ignore[attr-defined]
    page.keyboard.press(" ")  # type: ignore[attr-defined]
    page.wait_for_selector("[data-testid=learning-panel-runs]")  # type: ignore[attr-defined]
    assert page.locator("#reflect-start").is_enabled()  # type: ignore[attr-defined]
    _wait_focus(page, "learning-tab-runs")
    _wait_ready(page)
    page.keyboard.press("Home")  # type: ignore[attr-defined]
    focused = page.evaluate("() => document.activeElement.id")  # type: ignore[attr-defined]
    assert focused == "learning-tab-proposals"
    session.shot("learning-tabs")


def test_reflect_without_lessons_reports_back(session: Session) -> None:
    """With no model or no lessons the run ends at once; the page says why, as text."""
    page = session.page
    # The browser logs a failed request (409/4xx) as a console error by itself.
    session.console.expected.append("Failed to load resource")
    page.goto(session.server.base_url + "/learning?tab=runs")  # type: ignore[attr-defined]
    page.click("#reflect-start")  # type: ignore[attr-defined]
    page.wait_for_function(  # type: ignore[attr-defined]
        "() => !document.querySelector('#reflect-start').disabled"
        " && document.querySelector('#reflect-status').textContent.trim().length > 0"
    )
    status = page.text_content("#reflect-status") or ""  # type: ignore[attr-defined]
    assert status.strip()
    # The history is re-rendered after the run.
    page.wait_for_selector("#runs-history")  # type: ignore[attr-defined]
    session.shot("learning-reflect")
