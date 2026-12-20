"""Personas in a real browser: create one on the page, delete with the modal, pick it in the chat.

Opt in with ``uv run pytest -m browser tests/browser/test_personas_browser.py``.
The shared session fixture fails the test on any console error or native dialog.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.browser.conftest import Session, cancel_modal, confirm_modal

pytestmark = pytest.mark.browser


def _api(page: Any, path: str) -> Any:
    return json.loads(page.evaluate(f"fetch({json.dumps(path)}).then(r => r.text())"))


def test_create_pick_and_delete_a_persona(session: Session) -> None:
    page: Any = session.page
    base = session.server.base_url
    page.goto(base + "/personas?edit=new")
    page.fill("[data-testid=persona-name]", "Browser coach")
    page.fill("[data-testid=persona-role]", "Swing trading coach")
    page.select_option("[data-testid=persona-tone]", "teaching")
    page.fill("[data-testid=persona-always]", "Start with the weekly trend")
    page.click("[data-testid=persona-save]")
    page.wait_for_selector("text=Persona 'Browser coach' created.")
    preview = page.locator("[data-testid=persona-preview] pre").inner_text()
    assert "Start with the weekly trend" in preview
    assert "never place, modify or cancel orders" in preview
    session.shot("personas-page")

    # The Workspace chat lists it; picking it stores it on the chat.
    page.goto(base + "/workspace")
    picker = page.locator("[data-testid=chat-persona]")
    picker.wait_for()
    page.wait_for_function("() => document.querySelectorAll('#chat-persona option').length === 2")
    assert "(default)" in picker.locator("option").first.inner_text()
    value = page.eval_on_selector(
        "#chat-persona",
        "s => Array.from(s.options).find(o => o.textContent === 'Browser coach').value",
    )
    picker.select_option(value)
    page.wait_for_function(
        f"""async () => {{
          const r = await fetch('/api/chat/sessions');
          const body = await r.json();
          return body.sessions.some(s => s.persona_id === {json.dumps(value)});
        }}"""
    )

    # Delete asks in the app's modal: Cancel keeps it, Confirm deletes it.
    page.goto(base + f"/personas?edit={value}")
    item = page.locator(f"[data-persona-id='{value}']")
    item.locator("[data-testid=persona-delete]").click()
    cancel_modal(page)
    assert item.count() == 1
    item.locator("[data-testid=persona-delete]").click()
    confirm_modal(page)
    page.wait_for_selector("text=Persona 'Browser coach' deleted.")
    names = [p["name"] for p in _api(page, "/api/personas")["personas"]]
    assert "Browser coach" not in names
