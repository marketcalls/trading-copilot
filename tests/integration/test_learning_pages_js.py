"""Static checks on the Learning page's ES modules and templates.

The helpers are unit tested under node (tests/js/learning_*.test.mjs, run by
tests/integration/test_workspace_js.py). These checks cover what node cannot:
the modules are served as JavaScript, every import resolves to a file and a
real export, no HTML injection sink is used, only learning endpoints are
called, and the templates have no inline script, style or handler.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.conftest import LoggedIn

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "static"
LEARNING_JS = STATIC / "js" / "learning"
TEMPLATES = ROOT / "app" / "templates"
SOURCES = {p.name: p.read_text("utf-8") for p in sorted(LEARNING_JS.glob("*.js"))}
JS_TYPES = ("text/javascript", "application/javascript")
NAMED_IMPORT_RE = re.compile(r'import\s*\{([^}]*)\}\s*from\s*"([^"]+)"', re.S)
EXPORT_RE = re.compile(r"export\s+(?:async\s+)?(?:function|const|class|let)\s+([A-Za-z_$][\w$]*)")


def _code_only(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$|\s//\s.*$", "", source)


CODE = {name: _code_only(source) for name, source in SOURCES.items()}


def test_expected_modules_exist() -> None:
    for name in ("learning.js", "helpers.js", "api.js", "dom.js", "reflect.js"):
        assert name in SOURCES, name


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_modules_served_as_javascript(admin_client: LoggedIn, name: str) -> None:
    response = admin_client.client.get(f"/static/js/learning/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in JS_TYPES


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_named_imports_resolve_to_real_exports(name: str) -> None:
    for names, spec in NAMED_IMPORT_RE.findall(SOURCES[name]):
        assert spec.startswith(("./", "../")), f"{name}: bare import {spec!r}"
        target = (LEARNING_JS / spec).resolve()
        assert target.is_file(), f"{name}: {spec}"
        assert STATIC in target.parents, f"{name}: {spec} leaves static/"
        exported = set(EXPORT_RE.findall(target.read_text("utf-8")))
        for imported in (n.strip() for n in names.split(",")):
            if imported:
                assert imported in exported, f"{name}: {imported} is not exported by {spec}"


def test_no_html_injection_sinks() -> None:
    for name, code in CODE.items():
        for sink in (
            ".innerHTML",
            ".outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            "createContextualFragment",
            "DOMParser",
            'setAttribute("style"',
            ".style.",
        ):
            assert sink not in code, f"{name}: {sink}"
    # Model text (the streamed summary) is shown as text only.
    assert "summary.textContent = state.summary" in CODE["reflect.js"]


def test_calls_only_learning_endpoints() -> None:
    urls: set[str] = set()
    for code in CODE.values():
        urls.update(re.findall(r'[`"](/(?:api/)?learning[^`"]*)[`"]', code))
    assert urls
    for url in urls:
        assert url.startswith(("/api/learning/", "/learning/")), url
        assert not re.search(r"order|position|funds|account|holding", url, re.I), url


def test_mutations_send_the_csrf_header() -> None:
    assert '"X-CSRF-Token"' in CODE["api.js"]
    assert '"X-CSRF-Token"' in CODE["reflect.js"]
    assert 'credentials: "same-origin"' in CODE["api.js"]


def test_reflect_stop_asks_the_server() -> None:
    # Closing the stream does not stop a run (it lives in its own task).
    assert "endpoints.stopRun(" in CODE["reflect.js"]
    assert 'response.headers.get("x-reflection-run")' in CODE["reflect.js"]


def test_delete_needs_a_confirmation() -> None:
    learning = CODE["learning.js"]
    delete_at = learning.index("async function deleteMemory")
    body = learning[delete_at : learning.index("if (root)", delete_at)]
    assert body.index("confirmDialog(") < body.index('method: "DELETE"')
    # The shared in-page modal (static/js/modal.js), never a native dialog.
    assert "openConfirm(" in CODE["dom.js"]


def test_tabs_keyboard_pattern() -> None:
    learning = CODE["learning.js"]
    for key in ('"ArrowRight"', '"ArrowLeft"', '"Home"', '"End"'):
        assert key in learning, key


@pytest.mark.parametrize(
    "path",
    [TEMPLATES / "learning.html", *sorted((TEMPLATES / "partials" / "learning").glob("*.html"))],
    ids=lambda p: p.name,
)
def test_templates_have_no_inline_code(path: Path) -> None:
    text = path.read_text("utf-8")
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text) is None
    assert re.search(r"\son[a-z]+=", text) is None
    assert " style=" not in text and "<style" not in text
    assert "hx-on" not in text and "javascript:" not in text
    assert "| safe" not in text and "|safe" not in text
    assert "\u2014" not in text and "\u2013" not in text


def test_no_dashes_in_learning_sources() -> None:
    for name, source in SOURCES.items():
        assert "\u2014" not in source and "\u2013" not in source, name


def test_built_css_has_the_learning_classes() -> None:
    css = (STATIC / "css" / "app.css").read_text("utf-8")
    for cls in (".border-b-2", ".list-decimal", ".no-underline", ".rounded-b-none"):
        assert cls in css, cls
