"""Static checks on the workspace ES modules, plus the node unit tests.

The binding Phase 3 rules (the human never draws, no browser data feed, no
browser-side indicators, no inline markup injection) are checked here on the
source, since there is no browser in the test suite.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "static"
WORKSPACE_JS = STATIC / "js" / "workspace"
SOURCES = {p.name: p.read_text("utf-8") for p in sorted(WORKSPACE_JS.glob("*.js"))}


def _code_only(source: str) -> str:
    """The source without comments, so prose about a rule never trips its check."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$|\s//\s.*$", "", source)


CODE = {name: _code_only(source) for name, source in SOURCES.items()}
IMPORT_RE = re.compile(r'^\s*(?:import|export)\b[^"\';]*?from\s+"([^"]+)"', re.M | re.S)


def _resolve(spec: str, module: Path) -> Path:
    if spec.startswith("/static/"):
        return STATIC / spec.removeprefix("/static/")
    assert spec.startswith("./"), f"{module.name}: bare or parent import {spec!r}"
    return module.parent / spec


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_imports_resolve_to_files(name: str) -> None:
    module = WORKSPACE_JS / name
    for spec in IMPORT_RE.findall(SOURCES[name]):
        assert _resolve(spec, module).is_file(), f"{name}: {spec}"


def test_only_lib_names_the_vendor_build() -> None:
    for name, source in SOURCES.items():
        if name != "lib.js":
            assert "/static/vendor/" not in source, name
    assert "openalgo-charts.indicators" not in SOURCES["lib.js"]
    assert "openalgo-charts.widget" not in SOURCES["lib.js"]


def test_human_never_draws() -> None:
    joined = "\n".join(CODE.values())
    assert "setTool" not in joined
    assert ".copy(" not in joined and ".paste(" not in joined and ".cut(" not in joined
    assert "keydown" not in joined and "keyup" not in joined
    drawings = SOURCES["drawings.js"]
    assert re.search(
        r"gestures:\s*\{\s*dragCopy:\s*false,\s*boxSelect:\s*false,\s*measure:\s*false", drawings
    )
    assert "clipboard: null" in drawings
    assert "untracked(" in drawings
    # The chart's own keymap is off as well.
    assert "shortcuts: false" in SOURCES["chart.js"]


def test_swing_tool_registered_before_drawings_are_added() -> None:
    drawings = SOURCES["drawings.js"]
    constructor = drawings.index("constructor(chart, options)")
    register = drawings.index("registerSwingTool()", constructor)
    controller = drawings.index("new DrawingController", constructor)
    assert register < controller
    assert 'SWING_TOOL_ID = "copilot-swing"' in SOURCES["swing-tool.js"]


def test_month_interval_registered_explicitly() -> None:
    chart = SOURCES["chart.js"]
    assert (
        'registerInterval({ code: "M", bucketing: { mode: "calendar", unit: "month" } })' in chart
    )


def test_no_browser_data_feed_or_builtin_indicators() -> None:
    # OpenAlgoDataFeed would post the OpenAlgo key from the browser; it is
    # mentioned in comments only, never imported or exported.
    for name, source in SOURCES.items():
        for block in re.findall(r"(?:import|export)\s*\{([^}]*)\}", source):
            assert "OpenAlgoDataFeed" not in block, name
    joined = "\n".join(CODE.values())
    assert "chart.addIndicator(" not in joined
    assert "apikey" not in joined.lower()


def test_no_html_injection_sinks() -> None:
    for name, source in CODE.items():
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            assert sink not in source, f"{name}: {sink}"
        assert 'setAttribute("style"' not in source and "setAttribute('style'" not in source, name


def test_no_dashes_or_emoji_in_workspace_sources() -> None:
    for name, source in SOURCES.items():
        assert "\u2013" not in source and "\u2014" not in source, name
        assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", source), name


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_unit_tests() -> None:
    node = shutil.which("node")
    assert node
    result = subprocess.run(  # noqa: S603 (fixed argv, test-only)
        [node, "--test", str(ROOT / "tests" / "js")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
