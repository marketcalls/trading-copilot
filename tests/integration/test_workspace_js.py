"""Static checks on the workspace ES modules, plus the node unit tests.

The binding Phase 3 rules (the human never draws, no browser data feed, no
browser-side indicators, no inline markup injection) are checked here on the
source, since there is no browser in the test suite.
"""

from __future__ import annotations

import json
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
    # The only key handler is Escape-to-close on the popover dialog
    # (accessibility); no module listens for keys that could act on drawings.
    assert "keyup" not in joined
    for name, code in CODE.items():
        if name == "popover.js":
            assert code.count("keydown") == 1
            assert 'event.key !== "Escape"' in code
        else:
            assert "keydown" not in code, name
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


_NODE_CHECK = r"""
import { readFileSync } from "node:fs";
import { annotationToNative, swingOf } from "./native.js";
const items = JSON.parse(readFileSync(process.argv[process.argv.length - 1], "utf-8"));
const out = items.map((a) => {
  const drawn = annotationToNative(a, { theme: "dark", editable: true });
  return {
    id: a.id,
    semantic: a.semantic,
    swing: a.tool === "swing" ? swingOf(drawn[0]) : null,
    ai: drawn[0] && drawn[0].props ? drawn[0].props.ai ?? null : null,
    color: drawn[0] ? drawn[0].style.color : null,
    serverColor: a.native_themes.dark.native.style.color,
    count: drawn.length,
    serverCount: 1 + a.native_themes.dark.companions.length,
  };
});
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_server_native_drawings_render_unchanged_in_the_browser(tmp_path: Path) -> None:
    """One mapping: the browser draws what the server's adapter built.

    Every swing label, with a free-text label that is not the swing code,
    must come out of the registered tool's swingOf() as the semantic, and
    colours and companions must be the server's.
    """
    from app.services.chart.annotation_service import with_native
    from app.services.chart.semantics import SWING_LABELS

    def item(n: int, tool: str, semantic: str, label: str) -> dict[str, object]:
        points = [{"time": 1_700_000_000 + 86_400 * k, "price": 100.0 + k} for k in range(2)]
        return {
            "id": f"00000000-0000-4000-8000-{n:012d}",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "tool": tool,
            "semantic": semantic,
            "author": "agent",
            "status": "proposed",
            "points": points[: 2 if tool in ("zone", "trendline") else 1],
            "label": label,
            "note": None,
            "visible_on": None,
            "version": 1,
            "deleted": False,
        }

    items = [
        item(i, "swing", code, f"{code} after a long pullback")
        for i, code in enumerate(SWING_LABELS)
    ]
    items += [item(10, "trendline", "trend_down", "Down"), item(11, "zone", "demand", "Base")]
    natives = [with_native(a, theme="dark") for a in items]
    data = tmp_path / "natives.json"
    data.write_text(json.dumps(natives), "utf-8")
    script = WORKSPACE_JS / "_native_check.mjs"
    script.write_text(_NODE_CHECK, "utf-8")
    try:
        node = shutil.which("node")
        assert node
        result = subprocess.run(  # noqa: S603 (fixed argv, test-only)
            [node, str(script), str(data)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        script.unlink()
    assert result.returncode == 0, result.stderr
    for row in json.loads(result.stdout):
        if row["swing"] is not None:
            assert row["swing"] == row["semantic"], row
            assert row["ai"] is True, row
        assert row["color"] == row["serverColor"], row
        assert row["count"] == row["serverCount"], row
