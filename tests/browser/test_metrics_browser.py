"""The Learning dashboard in headless Chromium: the page loads clean and charts render.

Opt in with ``uv run pytest -m browser tests/browser/test_metrics_browser.py``.
The shared server has no history, so the page shows its empty states; the
chart renderer is then exercised through the page's own module with a
hand-written spec, to check the SVG and the built colour classes in a real
browser. The session fixture fails the test on any console error (a CSP
violation included).
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import Session

pytestmark = pytest.mark.browser

RENDER = """
async () => {
  const { buildChartModel, renderChart } = await import('/static/js/metrics/chart.js');
  const figure = document.createElement('figure');
  const canvas = document.createElement('div');
  canvas.className = 'relative h-48 w-full';
  const legend = document.createElement('ul');
  figure.append(canvas, legend);
  document.getElementById('metrics-root').append(figure);
  const spec = {
    id: 't', title: 'T', unit: 'percent', x_kind: 'date',
    x: ['2026-12-01', '2026-12-02', '2026-12-03'],
    series: [
      {key: 'a', label: 'Accepted', values: [0.5, 0.75, 1]},
      {key: 'r', label: 'Rejected <b>', values: [0.5, null, 0]},
    ],
  };
  const model = buildChartModel(spec, {width: canvas.clientWidth, height: canvas.clientHeight});
  renderChart(canvas, model, {legend});
  const path = canvas.querySelector('path');
  return {
    paths: canvas.querySelectorAll('path').length,
    dots: canvas.querySelectorAll('circle').length,
    stroke: getComputedStyle(path).stroke,
    legend: Array.from(legend.querySelectorAll('li')).map((li) => li.textContent),
    bold: legend.querySelectorAll('b').length,
    tooltip: canvas.querySelector('circle title').textContent,
  };
}
"""


def test_dashboard_loads_with_empty_states(session: Session) -> None:
    page = session.page
    page.goto(session.server.base_url + "/learning/dashboard")  # type: ignore[attr-defined]
    page.wait_for_selector("[data-testid=metrics-empty]")  # type: ignore[attr-defined]
    assert page.locator("[data-testid=metrics-tiles] .card").count() >= 8  # type: ignore[attr-defined]
    assert page.locator("[data-testid=metrics-chart-empty-reviews]").is_visible()  # type: ignore[attr-defined]
    # The filter form is a plain GET form: applying it keeps the values in the URL.
    page.select_option("#mf-bucket", "week")  # type: ignore[attr-defined]
    page.click("text=Apply filters")  # type: ignore[attr-defined]
    page.wait_for_url(lambda url: "bucket=week" in url)  # type: ignore[attr-defined]
    assert page.locator("#mf-bucket").input_value() == "week"  # type: ignore[attr-defined]
    session.shot("metrics-dashboard-empty")


def test_chart_renderer_draws_svg_with_theme_colours(session: Session) -> None:
    page = session.page
    page.goto(session.server.base_url + "/learning/dashboard")  # type: ignore[attr-defined]
    page.wait_for_selector("#metrics-root")  # type: ignore[attr-defined]
    out = page.evaluate(RENDER)  # type: ignore[attr-defined]
    # Accepted is one line; the gap in Rejected leaves two lone points and no line.
    assert out["paths"] == 1
    assert out["dots"] == 5
    assert out["stroke"] == "rgb(37, 125, 224)"
    assert out["legend"] == ["Accepted", "Rejected <b>"]
    assert out["bold"] == 0  # labels are text, never markup
    assert out["tooltip"] == "Accepted, 1 Dec: 50.0%"
    session.shot("metrics-chart-render")
