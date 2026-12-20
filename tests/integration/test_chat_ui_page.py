"""The Analyst chat panel in the workspace: markup, CSP rules, module files.

The panel's behaviour lives in the ES modules under static/js/chat/, unit
tested with node (tests/js/chat_*.test.mjs, run from
tests/integration/test_workspace_js.py). These tests cover the server-side
part: the panel renders, nothing inline, the modules are served and only
use safe DOM sinks, and the built CSS has the chat classes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.templating import templates
from tests.conftest import LoggedIn, create_admin

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "static"
CHAT_JS = STATIC / "js" / "chat"
CHAT_TEMPLATES = ROOT / "app" / "templates" / "partials" / "chat"
SOURCES = {p.name: p.read_text("utf-8") for p in sorted(CHAT_JS.glob("*.js"))}
JS_TYPES = ("text/javascript", "application/javascript")
IMPORT_RE = re.compile(r'^\s*(?:import|export)\b[^"\';]*?from\s+"([^"]+)"', re.M | re.S)
DYNAMIC_IMPORT_RE = re.compile(r'import\(\s*"([^"]+)"\s*\)')


def _code_only(source: str) -> str:
    """The source without comments, so prose about a rule never trips its check."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$|\s//\s.*$", "", source)


CODE = {name: _code_only(source) for name, source in SOURCES.items()}


def _panel(page: str) -> str:
    start = page.index('id="chat-root"')
    return page[start : page.index("</aside>", start)]


def test_expected_modules_exist() -> None:
    for name in ("chat.js", "sse.js", "render.js", "blocks.js", "snapshot.js", "sanitize.js"):
        assert name in SOURCES, name


def test_panel_needs_login(app: FastAPI, client: TestClient) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get("/workspace")
    assert response.status_code == 303


def test_panel_renders_in_the_workspace(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace").text
    assert 'data-testid="ws-chat-placeholder"' not in page
    assert "The Analyst agent arrives in Phase 5" not in page
    panel = _panel(page)
    for marker in (
        'id="chat-root"',
        'id="chat-model-badge"',
        'id="chat-new"',
        'id="chat-sessions-toggle"',
        'aria-controls="chat-sessions"',
        'id="chat-sessions"',
        'id="chat-session-items"',
        'id="chat-log"',
        'role="log"',
        'aria-live="polite"',
        "data-chat-empty",
        'id="chat-form"',
        '<label for="chat-input" class="sr-only">',
        'id="chat-input"',
        'id="chat-image"',
        'id="chat-image-note"',
        'id="chat-stop"',
        'id="chat-send"',
        "Enter to send, Shift+Enter for a new line.",
        'id="chat-tpl-user"',
        'id="chat-tpl-assistant"',
        'id="chat-tpl-tool"',
        'id="chat-tpl-warning"',
        'id="chat-tpl-session"',
        'data-slot="advice"',
        'data-slot="blocks"',
        'data-slot="tools"',
        "It never places orders.",
    ):
        assert marker in panel, marker
    # The annotation panel is still there and still refreshes on the event the
    # chat raises when the agent proposes drawings.
    assert "copilot:annotations-changed from:body" in page
    # Stop is hidden until a turn runs.
    assert re.search(r'<button type="button" id="chat-stop"[^>]*\bhidden\b', panel)


def test_panel_has_no_inline_script_style_or_handlers(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace").text
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page) is None
    panel = _panel(page)
    assert " style=" not in panel and "<style" not in panel
    assert re.search(r"\son[a-z]+=", panel) is None
    assert "hx-on" not in panel and "javascript:" not in panel


def test_module_tags_present(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace").text
    modules = re.findall(r'<script type="module" src="([^"]+)"></script>', page)
    assert any(m.endswith("/static/js/workspace/workspace.js") for m in modules)
    assert any(m.endswith("/static/js/chat/chat.js") for m in modules)


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_chat_modules_served_as_javascript(admin_client: LoggedIn, name: str) -> None:
    response = admin_client.client.get(f"/static/js/chat/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in JS_TYPES


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_chat_imports_resolve_to_files(name: str) -> None:
    module = CHAT_JS / name
    specs = IMPORT_RE.findall(SOURCES[name]) + DYNAMIC_IMPORT_RE.findall(SOURCES[name])
    for spec in specs:
        assert spec.startswith(("./", "../")), f"{name}: bare import {spec!r}"
        target = (module.parent / spec).resolve()
        assert target.is_file(), f"{name}: {spec}"
        assert STATIC in target.parents, f"{name}: {spec} leaves static/"


def test_blocks_mount_charts_with_the_read_only_mount() -> None:
    assert '"../workspace/readonly.js"' in SOURCES["blocks.js"]
    assert "mountReadOnlyChart" in CODE["blocks.js"]


def test_no_html_injection_sinks_in_chat_modules() -> None:
    for name, code in CODE.items():
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            "createContextualFragment",
        ):
            assert sink not in code, f"{name}: {sink}"
        assert 'setAttribute("style"' not in code, name
    # Parsed markup only reaches the page through the allow-list walker.
    for name, code in CODE.items():
        if "DOMParser" in code:
            assert name == "sanitize.js", name


def test_stream_post_sends_the_csrf_header() -> None:
    sse = CODE["sse.js"]
    assert '"X-CSRF-Token"' in sse
    assert 'method: "POST"' in sse
    assert "getReader()" in sse
    assert '"X-CSRF-Token"' in CODE["chat.js"]


def test_chat_calls_only_chat_endpoints() -> None:
    urls = set()
    for code in CODE.values():
        urls.update(re.findall(r"`\$\{API\}([^`]*)`", code))
    assert urls, "no chat API calls found"
    for url in urls:
        assert not re.search(r"order|position|funds|account|holding", url, re.I), url
    assert 'const API = "/api/chat"' in CODE["chat.js"]


def test_annotation_changes_are_announced() -> None:
    chat = CODE["chat.js"]
    assert "announceAnnotationsChanged" in chat
    assert 'case "annotations"' in chat


def test_workspace_answers_the_chat_events() -> None:
    workspace = (STATIC / "js" / "workspace" / "workspace.js").read_text("utf-8")
    assert '"copilot:workspace-context"' in workspace
    assert '"copilot:open-in-workspace"' in workspace
    assert '"copilot:workspace-context"' in CODE["snapshot.js"]
    assert '"copilot:open-in-workspace"' in CODE["chat.js"]


def test_snapshot_uses_the_chart_screenshot_only_for_vision_models() -> None:
    snap = CODE["snapshot.js"]
    assert "takeScreenshot()" in snap
    assert "model.vision === true" in snap


def test_keyboard_enter_sends_shift_enter_newlines() -> None:
    chat = CODE["chat.js"]
    assert '"keydown"' in chat
    assert 'event.key !== "Enter" || event.shiftKey' in chat
    assert "event.isComposing" in chat


def test_session_rows_rendered_by_the_server_are_escaped() -> None:
    html = templates.env.get_template("partials/chat/_session_list.html").render(
        chat_sessions=[{"id": "s1", "title": "<script>alert(1)</script>", "updated_at": ""}]
    )
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    empty = templates.env.get_template("partials/chat/_session_list.html").render()
    assert "No saved chats yet." in empty


def test_built_css_has_the_chat_classes() -> None:
    css = (STATIC / "css" / "app.css").read_text("utf-8")
    for cls in (
        ".chat-panel",
        ".chat-log",
        ".chat-msg-assistant",
        ".chat-brief-facts",
        ".chat-brief-interpretation",
        ".chat-confidence-high",
        ".chat-confidence-low",
        ".chat-tool-failed",
        ".chat-callout-warning",
        ".chat-block-error",
        ".chat-tile-value",
        ".chat-chart-canvas",
        ".chat-advice",
    ):
        assert cls in css, cls


def test_no_dashes_or_emoji_in_chat_sources() -> None:
    files = list(CHAT_JS.glob("*.js")) + list(CHAT_TEMPLATES.glob("*.html"))
    files += list((ROOT / "tests" / "js").glob("chat_*.mjs"))
    for path in files:
        text = path.read_text("utf-8")
        assert "\u2013" not in text and "\u2014" not in text, path.name
        assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text), path.name
