"""The app never opens the browser's native alert, confirm or prompt dialogs.

Every confirmation goes through the shared in-page modal (partials/_modal.html,
static/js/modal.js). This scans app/templates and app/static/js (vendor
files and htmx.min.js excluded) with comments removed, and fails on:

- ``window.alert`` / ``window.confirm`` / ``window.prompt`` (also via
  ``globalThis``, ``self``, ``top`` or ``parent``), called or not;
- a bare call ``alert(``, ``confirm(`` or ``prompt(``, unless the same file
  declares a local binding of that name (``const alert = ...`` or
  ``function alert(``), which then is clearly not the global.

hx-confirm stays allowed: modal.js intercepts htmx:confirm, so the question
appears in the modal (the browser tests also fail on any native dialog).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app" / "templates"
JS = ROOT / "app" / "static" / "js"
EXCLUDED_NAMES = {"htmx.min.js"}
EXCLUDED_DIRS = {"vendor"}
NAMES = ("alert", "confirm", "prompt")

GLOBAL_ACCESS = re.compile(
    r"\b(?:window|globalThis|self|top|parent)\s*\.\s*(alert|confirm|prompt)\b"
)
GLOBAL_INDEX = re.compile(r"\b(?:window|globalThis)\s*\[\s*[\"'`](alert|confirm|prompt)[\"'`]\s*\]")
# Not preceded by a word character, "." (a method such as modal.confirm),
# "$" or "-" (an attribute such as data-confirm=...).
BARE_CALL = re.compile(r"(?<![\w.$-])(alert|confirm|prompt)\s*\(")


def _local_binding(name: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:const|let|var|function)\s+{name}\b|\(\s*{name}\s*[,)]")


def _strip_js_comments(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    # Line comments: "//" at the start of a line or after whitespace, so URLs
    # inside strings ("https://...") survive.
    return re.sub(r"(?m)(^|\s)//.*$", r"\1", source)


def _strip_template_comments(source: str) -> str:
    source = re.sub(r"\{#.*?#\}", "", source, flags=re.S)
    return re.sub(r"<!--.*?-->", "", source, flags=re.S)


def _sources() -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(JS.rglob("*.js")):
        if path.name in EXCLUDED_NAMES or EXCLUDED_DIRS & set(path.relative_to(JS).parts):
            continue
        files[str(path.relative_to(ROOT))] = _strip_js_comments(path.read_text("utf-8"))
    for path in sorted(TEMPLATES.rglob("*.html")):
        files[str(path.relative_to(ROOT))] = _strip_template_comments(path.read_text("utf-8"))
    return files


def native_dialog_uses(name: str, source: str) -> list[str]:
    """Offending snippets in one (comment-free) source."""
    found = [m.group(0) for m in GLOBAL_ACCESS.finditer(source)]
    found += [m.group(0) for m in GLOBAL_INDEX.finditer(source)]
    for match in BARE_CALL.finditer(source):
        if not _local_binding(match.group(1)).search(source):
            line = source.count("\n", 0, match.start()) + 1
            found.append(f"{name}:{line}: {match.group(0)}")
    return found


SOURCES = _sources()


def test_sources_were_found() -> None:
    assert any(name.endswith("modal.js") for name in SOURCES)
    assert any(name.endswith("base.html") for name in SOURCES)
    assert not any(name.endswith("htmx.min.js") for name in SOURCES)


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_no_native_dialogs(name: str) -> None:
    assert native_dialog_uses(name, SOURCES[name]) == []


@pytest.mark.parametrize(
    "snippet",
    [
        'window.alert("x")',
        "if (window.confirm('Delete?')) go();",
        "const answer = prompt('Name?');",
        "confirm ('Sure?')",
        'globalThis["alert"]("x")',
        "self.prompt('x')",
        "const f = window.confirm;",
    ],
)
def test_the_guard_catches_native_dialogs(snippet: str) -> None:
    assert native_dialog_uses("snippet.js", snippet)


@pytest.mark.parametrize(
    "snippet",
    [
        "confirmDialog({ title: 'x' })",
        "modal.confirm()",
        "openConfirm({ title: 'Delete?' })",
        '<form hx-confirm="Delete this lesson?">',
        '<a data-confirm="Leave?" href="/x">',
        # A local helper named alert (workspace/view.js) is not the global.
        "const alert = (id) => make(id);\nthis.errors = { a: alert('x') };",
        "issueRequest(true); // the browser's confirm() is never used",
    ],
)
def test_the_guard_allows_lookalikes(snippet: str) -> None:
    assert native_dialog_uses("snippet.js", _strip_js_comments(snippet)) == []


def test_hx_confirm_is_routed_through_the_modal() -> None:
    modal = (JS / "modal.js").read_text("utf-8")
    assert '"htmx:confirm"' in modal
    assert "issueRequest(true)" in modal
    assert "preventDefault()" in modal
    base = (TEMPLATES / "base.html").read_text("utf-8")
    assert "path='js/modal.js'" in base and 'type="module"' in base
    assert '{% include "partials/_modal.html" %}' in base


def test_the_modal_markup_is_accessible() -> None:
    markup = (TEMPLATES / "partials" / "_modal.html").read_text("utf-8")
    assert '<dialog id="app-modal"' in markup
    assert 'aria-labelledby="app-modal-title"' in markup
    assert 'aria-describedby="app-modal-body"' in markup
    for part in ("data-modal-title", "data-modal-body", "data-modal-confirm", "data-modal-cancel"):
        assert part in markup
    # Buttons only: no form that could submit the page by accident.
    assert "<form" not in markup


DESTRUCTIVE_FORMS = {
    "app/templates/partials/lessons/_lesson_form.html": "/lessons/{{ lesson.id }}/delete",
    "app/templates/settings/_openalgo.html": "/settings/openalgo/key/delete",
    "app/templates/settings/_models.html": "/settings/openai-key/delete",
    "app/templates/settings/_chatgpt.html": "/settings/chatgpt/disconnect",
    "app/templates/partials/_annotation_panel.html": "/api/chart/annotations/clear-agent",
    "app/templates/settings/_limits.html": "{{ panel.reset_action }}",
    "app/templates/settings/_chart.html": "/settings/chart/reset",
}


@pytest.mark.parametrize("path", sorted(DESTRUCTIVE_FORMS))
def test_destructive_htmx_actions_ask_first(path: str) -> None:
    source = (ROOT / path).read_text("utf-8")
    action = DESTRUCTIVE_FORMS[path]
    for match in re.finditer(r'hx-post="' + re.escape(action) + r'"', source):
        tag_end = source.index(">", match.end())
        tag_start = source.rindex("<", 0, match.start())
        assert "hx-confirm=" in source[tag_start:tag_end], f"{path}: {action}"


@pytest.mark.parametrize(
    ("path", "marker"),
    [
        ("app/static/js/learning/learning.js", "async function deleteMemory"),
        ("app/static/js/learning/learning.js", "async function undoPreference"),
        ("app/static/js/learning/learning.js", "async function toggleBestPractice"),
        ("app/static/js/skills/detail.js", "async function onRollback"),
        ("app/static/js/skills/detail.js", "async function onReject"),
        ("app/static/js/skills/actions.js", "export async function toggleSkill"),
        ("app/static/js/skills/library.js", "async function submitImport"),
        ("app/static/js/workspace/workspace.js", "async clearAgent()"),
    ],
)
def test_destructive_script_actions_ask_first(path: str, marker: str) -> None:
    source = (ROOT / path).read_text("utf-8")
    start = source.index(marker)
    body = source[start : start + 2500]
    asks = min(i for i in (body.find("confirmDialog("), body.find("openConfirm(")) if i >= 0)
    senders = ("requestJson(", "fetch(", "postJSON(", "versionAction(card", "proposalAction(card")
    sends = min(i for i in (body.find(s) for s in senders) if i >= 0)
    assert asks < sends, f"{path}: {marker} sends before it asks"


# Plain forms (no htmx) ask through data-confirm, which modal.js intercepts.
PLAIN_DESTRUCTIVE_FORMS = {
    "app/templates/partials/_tf_custom_list.html": (
        "/timeframes/custom/{{ tf.code | urlencode }}/delete"
    ),
}


@pytest.mark.parametrize("path", sorted(PLAIN_DESTRUCTIVE_FORMS))
def test_destructive_plain_forms_ask_first(path: str) -> None:
    source = (ROOT / path).read_text("utf-8")
    action = PLAIN_DESTRUCTIVE_FORMS[path]
    matches = list(re.finditer(r'action="' + re.escape(action) + r'"', source))
    assert matches, f"{path}: {action} not found"
    for match in matches:
        tag_end = source.index(">", match.end())
        tag_start = source.rindex("<", 0, match.start())
        assert "data-confirm=" in source[tag_start:tag_end], f"{path}: {action}"
