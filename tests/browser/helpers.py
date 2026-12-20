"""Page helpers for the browser tests.

The chart lives in ES modules with no window globals. Each chart's wrapper
element carries a non-enumerable ``copilotView`` property (see
static/js/workspace/view.js), which these helpers read through
``page.evaluate``: the drawing controller, the loaded bars, the indicator
series. Server state is read through the JSON API with the page's own
session cookie and CSRF token, so the checks see exactly what the app stores.
"""

from __future__ import annotations

from typing import Any

CHART = "[data-testid=ws-chart]"

# JavaScript run in the page. `idx` picks the chart in DOM order (the grid
# layout has four).
JS_VIEW = "(idx) => document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView"

JS_DRAWINGS = """(idx) => {
  const view = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
  if (!view || !view.layer) return [];
  return view.layer.draw.drawings().map((d) => ({
    id: d.id, tool: d.tool, points: d.points, style: d.style, props: d.props,
    policy: d.policy, text: d.text || null, visible: d.visible !== false,
  }));
}"""

JS_SCREEN = """([idx, id]) => {
  const view = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
  const pts = view.layer.draw.screenPoints(id);
  if (!pts) return null;
  const rect = view.chartEl.getBoundingClientRect();
  return pts.map((p) => ({ x: rect.left + p.x, y: rect.top + p.y }));
}"""

JS_PAINTED_COLOURS = """(idx) => {
  // Distinct colours across the chart's canvases: a blank chart has a handful,
  // a chart with candles, grid and labels has many.
  const view = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
  const seen = new Set();
  for (const canvas of view.chartEl.querySelectorAll('canvas')) {
    if (!canvas.width || !canvas.height) continue;
    const ctx = canvas.getContext('2d');
    if (!ctx) continue;
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    for (let i = 0; i < data.length; i += 4 * 97) {
      if (data[i + 3] === 0) continue;
      seen.add((data[i] << 16) | (data[i + 1] << 8) | data[i + 2]);
    }
  }
  return seen.size;
}"""


def csrf(page: Any) -> str:
    return str(page.get_attribute('meta[name="csrf-token"]', "content") or "")


def api(page: Any, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    """Call the JSON API from inside the page (same cookie, same CSRF header)."""
    return tuple(
        page.evaluate(
            """async ([method, path, body, token]) => {
              const init = { method, credentials: 'same-origin',
                             headers: { Accept: 'application/json', 'X-CSRF-Token': token } };
              if (body !== null) {
                init.headers['Content-Type'] = 'application/json';
                init.body = JSON.stringify(body);
              }
              const r = await fetch(path, init);
              let data = null;
              try { data = await r.json(); } catch { data = null; }
              return [r.status, data];
            }""",
            [method, path, body, csrf(page)],
        )
    )


def open_workspace(page: Any, base_url: str, symbol: str, tf: str = "D") -> None:
    page.goto(f"{base_url}/workspace?symbol={symbol}&exchange=NSE&tf={tf}")
    wait_chart_ready(page, 0)


def wait_chart_ready(page: Any, idx: int = 0, timeframe: str | None = None) -> None:
    """Wait until chart ``idx`` has bars (on ``timeframe`` if given) and its annotation layer."""
    page.wait_for_function(
        """([idx, tf]) => {
          const v = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
          return Boolean(v && v.loader && v.loader.bars.length > 0 && v.layer
                         && (!tf || v.timeframe === tf));
        }""",
        arg=[idx, timeframe],
    )


def wait_annotations(page: Any, count: int, idx: int = 0) -> None:
    page.wait_for_function(
        """([idx, n]) => {
          const v = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
          return Boolean(v && v.layer && v.layer.annotations.size === n);
        }""",
        arg=[idx, count],
    )


def layer_annotations(page: Any, idx: int = 0) -> list[dict[str, Any]]:
    return list(
        page.evaluate(
            """(idx) => {
              const v = document.querySelectorAll('[data-testid=ws-chart]')[idx]?.copilotView;
              return v && v.layer ? [...v.layer.annotations.values()] : [];
            }""",
            idx,
        )
    )


def drawings(page: Any, idx: int = 0) -> list[dict[str, Any]]:
    return list(page.evaluate(JS_DRAWINGS, idx))


def screen_points(page: Any, drawing_id: str, idx: int = 0) -> list[dict[str, float]]:
    points = page.evaluate(JS_SCREEN, [idx, drawing_id])
    assert points, f"drawing {drawing_id} is not on screen"
    return list(points)


def run_demo(page: Any) -> dict[str, Any]:
    """Press the toolbar's Demo proposals button and return the server's answer."""
    with page.expect_response(lambda r: r.url.endswith("/api/chart/annotations/demo")) as info:
        page.click("[data-testid=ws-demo]")
    body = info.value.json()
    assert body["created"], body
    wait_annotations(page, len(body["created"]))
    return dict(body)


def server_annotations(
    page: Any, symbol: str, timeframe: str = "D", include_rejected: bool = True
) -> list[dict[str, Any]]:
    flag = 1 if include_rejected else 0
    status, body = api(
        page,
        "GET",
        f"/api/chart/annotations?symbol={symbol}&exchange=NSE&timeframe={timeframe}"
        f"&include_rejected={flag}",
    )
    assert status == 200, body
    return list(body["annotations"])


def by_tool(items: list[dict[str, Any]], tool: str, semantic: str | None = None) -> dict[str, Any]:
    for item in items:
        if item["tool"] == tool and (semantic is None or item["semantic"] == semantic):
            return item
    raise AssertionError(f"no {tool} {semantic or ''} in {[i['tool'] for i in items]}")


def click_drawing(page: Any, drawing_id: str, idx: int = 0, *, along: float | None = None) -> None:
    """Click a drawing at its first anchor (on the line or the zone corner).

    ``along`` clicks a horizontal line at that fraction of the chart width
    instead, away from the right edge where the popover opens.
    """
    point = screen_points(page, drawing_id, idx)[0]
    x = point["x"]
    if along is not None:
        box = page.locator(CHART).nth(idx).bounding_box()
        x = box["x"] + box["width"] * along
    page.mouse.click(x, point["y"])


def close_popover(page: Any) -> None:
    pop = popover(page)
    if pop.count():
        pop.get_by_role("button", name="Close").click()
        pop.wait_for(state="hidden")


def select_drawing(page: Any, annotation: dict[str, Any], idx: int = 0) -> Any:
    """Click an annotation's drawing and wait for its own popover."""
    close_popover(page)
    along = 0.3 if annotation["tool"] == "hline" else None
    click_drawing(page, annotation["id"], idx, along=along)
    pop = popover(page)
    pop.wait_for()
    title = annotation.get("label") or annotation["semantic"]
    page.wait_for_function(
        """(title) => {
          const el = document.querySelector('[data-testid=ws-popover]');
          return el && !el.classList.contains('hidden') && el.textContent.includes(title);
        }""",
        arg=title[:40],
    )
    return pop


def popover(page: Any) -> Any:
    return page.locator("[data-testid=ws-popover]:visible")
