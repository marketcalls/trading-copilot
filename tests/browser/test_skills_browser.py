"""The Skills pages in headless Chromium: import, diff, test, approve, roll back, toggle.

Opt in with ``uv run pytest -m browser tests/browser/test_skills_browser.py``.
The page must log no console error (the session fixture checks it). Bundles
are built in the test with the Skills Markdown exporter, then uploaded
through the library's import form like a user would.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.skills import markdown as md
from app.services.skills.model import SkillSpec
from tests.browser.conftest import Session, confirm_modal

pytestmark = pytest.mark.browser

HOSTILE = '<img src=x onerror="window.__xss=1">'


def _bundle(tmp_path: Path, name: str, touches: int, extra_step: str | None) -> Path:
    steps = ["Load the weekly bars", "Find balance zones"]
    if extra_step:
        steps.append(extra_step)
    spec = SkillSpec.model_validate(
        {
            "name": name,
            "title": "Weekly balance zones",
            "description": "Mark balance zones on the weekly chart.",
            "triggers": {"timeframes": ["W"], "task_tags": ["balance_zone"]},
            "steps": steps,
            "tool_params": {"balance_min_touches": touches},
        }
    )
    path = tmp_path / f"{name}-{touches}.zip"
    path.write_bytes(md.to_zip(md.bundle_files(spec, None)))
    return path


def _import(session: Session, bundle: Path) -> None:
    page = session.page
    page.goto(session.server.base_url + "/skills")  # type: ignore[attr-defined]
    page.set_input_files("#import-file", str(bundle))  # type: ignore[attr-defined]
    page.click("#import-form button[type=submit]")  # type: ignore[attr-defined]
    confirm_modal(page, "Import skill")
    page.wait_for_selector("[data-testid=skill-detail]")  # type: ignore[attr-defined]


def test_import_diff_test_approve_rollback(session: Session, tmp_path: Path) -> None:
    page = session.page
    base = session.server.base_url

    # A wrong file is refused in the browser, before any upload.
    page.goto(base + "/skills")  # type: ignore[attr-defined]
    wrong = tmp_path / "notes.txt"
    wrong.write_text("not a zip", "utf-8")
    page.set_input_files("#import-file", str(wrong))  # type: ignore[attr-defined]
    page.click("#import-form button[type=submit]")  # type: ignore[attr-defined]
    page.wait_for_selector("#import-file-error:has-text('.zip')")  # type: ignore[attr-defined]

    _import(session, _bundle(tmp_path, "weekly-balance", 3, None))
    assert page.locator("[data-testid=diff-single]").is_visible()  # type: ignore[attr-defined]
    assert page.locator("[data-testid=approve-no-test]").count() == 1  # type: ignore[attr-defined]

    # Test v1, then approve it (no lesson matched, so the panel says so).
    page.click("[data-action=test][data-version='1']")  # type: ignore[attr-defined]
    page.wait_for_selector("#version-1 [data-testid=test-run]")  # type: ignore[attr-defined]
    page.click("#version-1 [data-approve-details] summary")  # type: ignore[attr-defined]
    assert page.locator("#version-1 [data-testid=approve-no-lessons]").is_visible()  # type: ignore[attr-defined]
    page.click("#version-1 [data-action=approve]")  # type: ignore[attr-defined]
    page.wait_for_selector("#version-1 [data-testid=is-current]")  # type: ignore[attr-defined]

    # A second import of the same name is a new version: the diff shows it.
    _import(session, _bundle(tmp_path, "weekly-balance", 4, f"Check {HOSTILE}"))
    page.wait_for_selector("[data-testid=diff-summary]")  # type: ignore[attr-defined]
    summary = page.locator("[data-testid=diff-summary]").inner_text()  # type: ignore[attr-defined]
    assert "v1 to v2" in summary
    assert "steps" in summary and "tool parameters" in summary
    added = page.locator("#diff-output li[data-op=add]").all_inner_texts()  # type: ignore[attr-defined]
    assert any(HOSTILE in text for text in added), added  # shown as text
    assert page.evaluate("() => window.__xss === undefined")  # type: ignore[attr-defined]
    page.check("input[data-diff-mode][value=split]")  # type: ignore[attr-defined]
    page.wait_for_selector("#diff-output table td[data-op=add]")  # type: ignore[attr-defined]
    session.shot("skills-diff-split")

    # Approve v2 after a test, then roll back to v1 through the dialog.
    page.click("[data-action=test][data-version='2']")  # type: ignore[attr-defined]
    page.wait_for_selector("#version-2 [data-testid=test-run]")  # type: ignore[attr-defined]
    page.click("#version-2 [data-approve-details] summary")  # type: ignore[attr-defined]
    page.click("#version-2 [data-action=approve]")  # type: ignore[attr-defined]
    page.wait_for_selector("#version-2 [data-testid=is-current]")  # type: ignore[attr-defined]
    page.click("[data-action=rollback][data-version='1']")  # type: ignore[attr-defined]
    confirm_modal(page, "Roll back to v1")
    page.wait_for_selector("#version-1 [data-testid=is-current]")  # type: ignore[attr-defined]
    session.shot("skills-detail")

    # Disable it from the library; the card re-renders with the switch off.
    page.goto(base + "/skills")  # type: ignore[attr-defined]
    switch = page.locator("[data-action=toggle-skill]").first  # type: ignore[attr-defined]
    assert switch.get_attribute("aria-checked") == "true"
    switch.click()
    confirm_modal(page, "Disable skill")
    page.wait_for_selector("[data-action=toggle-skill][aria-checked=false]")  # type: ignore[attr-defined]
    session.shot("skills-library")


def test_a_refused_test_gives_the_button_its_label_back(session: Session, tmp_path: Path) -> None:
    """A 409 (another replay holds the lock) must not leave "Replay running" on the button."""
    page = session.page
    session.console.expected.append("409")
    _import(session, _bundle(tmp_path, "weekly-busy", 3, None))

    def busy(route: object) -> None:
        route.fulfill(  # type: ignore[attr-defined]
            status=409,
            content_type="application/json",
            body='{"detail": "a replay is already running; try again when it finishes", '
            '"error_type": "busy"}',
        )

    page.route("**/versions/1/test", busy)  # type: ignore[attr-defined]
    button = page.locator("[data-action=test][data-version='1']")  # type: ignore[attr-defined]
    label = button.inner_text()
    button.click()
    page.wait_for_selector("#version-1 [data-version-error]:has-text('already running')")  # type: ignore[attr-defined]
    assert button.inner_text() == label
    assert button.is_enabled()
