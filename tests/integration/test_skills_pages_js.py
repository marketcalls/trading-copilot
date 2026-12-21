"""Static checks on the Skills pages' ES modules and templates.

The pure helpers (diff.js, build_state.js, api.js) are unit tested under node
(tests/js/skills_*.test.mjs, run by tests/integration/test_workspace_js.py).
These checks cover what node cannot: the modules are served as JavaScript,
every import resolves to a file and a real export, no HTML injection sink is
used, only skill and learning endpoints are called, mutations carry the CSRF
header, and the templates have no inline script, style or handler.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.conftest import LoggedIn

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "static"
SKILLS_JS = STATIC / "js" / "skills"
TEMPLATES = ROOT / "app" / "templates"
SOURCES = {p.name: p.read_text("utf-8") for p in sorted(SKILLS_JS.glob("*.js"))}
JS_TYPES = ("text/javascript", "application/javascript")
IMPORT_RE = re.compile(r'(?:import|export)\s*\{([^}]*)\}\s*from\s*"([^"]+)"', re.S)
EXPORT_RE = re.compile(r"export\s+(?:async\s+)?(?:function|const|class|let)\s+([A-Za-z_$][\w$]*)")
REEXPORT_RE = re.compile(r"export\s*\{([^}]*)\}\s*from", re.S)
SKILL_TEMPLATES = [
    TEMPLATES / "skills.html",
    TEMPLATES / "skill_detail.html",
    *sorted((TEMPLATES / "partials" / "skills").glob("*.html")),
]


def _code_only(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$|\s//\s.*$", "", source)


CODE = {name: _code_only(source) for name, source in SOURCES.items()}


def _exports(path: Path) -> set[str]:
    text = path.read_text("utf-8")
    names = set(EXPORT_RE.findall(text))
    for group in REEXPORT_RE.findall(text):
        names.update(n.strip() for n in group.split(",") if n.strip())
    return names


def test_expected_modules_exist() -> None:
    for name in (
        "api.js",
        "actions.js",
        "build_state.js",
        "builder.js",
        "detail.js",
        "diff.js",
        "dom.js",
        "library.js",
    ):
        assert name in SOURCES, name


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_modules_served_as_javascript(admin_client: LoggedIn, name: str) -> None:
    response = admin_client.client.get(f"/static/js/skills/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in JS_TYPES


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_named_imports_resolve_to_real_exports(name: str) -> None:
    for names, spec in IMPORT_RE.findall(SOURCES[name]):
        assert spec.startswith(("./", "../")), f"{name}: bare import {spec!r}"
        target = (SKILLS_JS / spec).resolve()
        assert target.is_file(), f"{name}: {spec}"
        assert STATIC in target.parents, f"{name}: {spec} leaves static/"
        exported = _exports(target)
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
    # Model text (builder notes, replay lines, diff lines) is shown as text only.
    assert "log.textContent = plainNotes(state.log" in CODE["builder.js"]
    assert "item.textContent = line" in CODE["builder.js"]
    assert "document.createTextNode(row.text)" in CODE["detail.js"]


def test_calls_only_skill_and_learning_endpoints() -> None:
    urls: set[str] = set()
    for code in CODE.values():
        urls.update(re.findall(r'[`"](/(?:api/)?(?:skills|learning)[^`"]*)[`"]', code))
    assert urls
    for url in urls:
        assert url.startswith(("/api/skills", "/skills/", "/api/learning/")), url
        assert not re.search(r"order|position|funds|account|holding", url, re.I), url


def test_mutations_send_the_csrf_header() -> None:
    # JSON calls go through learning/api.js (requestJson); the import upload
    # and the builder stream set the header themselves.
    assert '"X-CSRF-Token": csrfToken()' in CODE["library.js"]
    assert "postSSE(" in CODE["builder.js"]
    # Stop asks the server: the run lives in its own task.
    # (learning/stop.js also covers a Stop pressed before the run id is known).
    assert "skillEndpoints.stopBuild(runId)" in CODE["builder.js"]
    assert "new RunStopper(" in CODE["builder.js"]
    assert 'credentials: "same-origin"' in CODE["library.js"]


def test_rollback_needs_a_confirmation() -> None:
    detail = CODE["detail.js"]
    body = detail[
        detail.index("async function onRollback") : detail.index("async function onReject")
    ]
    assert body.index("confirmDialog(") < body.index("versionAction(")


def test_learning_page_turns_drafts_into_skills() -> None:
    learning = (STATIC / "js" / "learning" / "learning.js").read_text("utf-8")
    api = (STATIC / "js" / "learning" / "api.js").read_text("utf-8")
    assert 'action === "to-skill"' in learning
    assert "endpoints.toSkill(id)" in learning
    assert "/to-skill`" in api


@pytest.mark.parametrize("path", SKILL_TEMPLATES, ids=lambda p: p.name)
def test_templates_have_no_inline_code(path: Path) -> None:
    text = path.read_text("utf-8")
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text) is None
    assert re.search(r"\son[a-z]+=", text) is None
    assert " style=" not in text and "<style" not in text
    assert "hx-on" not in text and "javascript:" not in text
    assert "| safe" not in text and "|safe" not in text


def test_no_dashes_or_emoji_in_skills_sources() -> None:
    files = [*SKILLS_JS.glob("*.js"), *SKILL_TEMPLATES, ROOT / "app" / "api" / "skills_views.py"]
    files.append(ROOT / "app" / "api" / "routes" / "skills_pages.py")
    for path in files:
        text = path.read_text("utf-8")
        assert "\u2013" not in text and "\u2014" not in text, path.name
        assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text), path.name


def test_built_css_has_the_skills_classes() -> None:
    css = (STATIC / "css" / "app.css").read_text("utf-8")
    for cls in (".bg-green-50", ".bg-red-50", ".max-h-64", ".h-20"):
        assert cls in css, cls
