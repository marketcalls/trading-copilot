// Unit tests for the Learning dashboard chart and table shaping.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  SERIES_CLASSES,
  buildChartModel,
  formatValue,
  niceStep,
  normaliseSpec,
  segments,
  tickIndices,
  xLabel,
  yScale,
  yTickLabel,
} from "../../app/static/js/metrics/chart.js";
import { compareValues, nextDirection, parseNumber, sortRows } from "../../app/static/js/metrics/table.js";
import { chartsById, isMetricsUrl } from "../../app/static/js/metrics/dashboard.js";

const spec = (over = {}) => ({
  id: "reviews",
  title: "Reviews",
  unit: "percent",
  x_kind: "date",
  x: ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"],
  series: [
    { key: "a", label: "Accepted", values: [0.5, null, 1, 0.75] },
    { key: "r", label: "Rejected", values: [0.5, null, 0, 0.25] },
  ],
  empty: false,
  ...over,
});

test("formatValue matches the server's formats and never prints 0 for no data", () => {
  assert.equal(formatValue(0.625, "percent"), "62.5%");
  assert.equal(formatValue(0.4, "atr"), "0.40 ATR");
  assert.equal(formatValue(2, "bars"), "2.0 bars");
  assert.equal(formatValue(3.4, "count"), "3");
  assert.equal(formatValue(1.25, "decimal"), "1.25");
  assert.equal(formatValue(null, "percent"), "No data");
  assert.equal(formatValue(Number.NaN, "count"), "No data");
});

test("xLabel shortens IST dates and keeps category keys", () => {
  assert.equal(xLabel("2026-12-07", "date"), "7 Dec");
  assert.equal(xLabel("v3", "category"), "v3");
  assert.equal(xLabel("junk", "date"), "junk");
  // Hour buckets (before and after an approval inside one day).
  assert.equal(xLabel("2026-12-20T22:00", "date"), "20 Dec 22:00");
});

test("tickIndices keeps first and last and at most max labels", () => {
  assert.deepEqual(tickIndices(0), []);
  assert.deepEqual(tickIndices(3), [0, 1, 2]);
  const many = tickIndices(30, 6);
  assert.equal(many.length, 6);
  assert.equal(many[0], 0);
  assert.equal(many.at(-1), 29);
});

test("yScale: rates span 0 to 100%, others start at 0 with nice steps", () => {
  assert.deepEqual(yScale([{ values: [0.2] }], "percent"), { min: 0, max: 1, ticks: [0, 0.25, 0.5, 0.75, 1] });
  const counts = yScale([{ values: [0, 7, null] }], "count");
  assert.equal(counts.min, 0);
  assert.ok(counts.max >= 7);
  assert.ok(counts.ticks.every((t) => Number.isInteger(t)));
  const empty = yScale([{ values: [null] }], "decimal");
  assert.equal(empty.max > 0, true);
  assert.equal(niceStep(10, 4), 5);
  assert.equal(niceStep(0.9, 4), 0.5);
});

test("segments break lines at gaps", () => {
  assert.deepEqual(segments([1, null, 2, 3, null]), [[0], [2, 3]]);
  assert.deepEqual(segments([null, null]), []);
});

test("normaliseSpec pads and cleans values and refuses junk", () => {
  assert.equal(normaliseSpec(null), null);
  assert.equal(normaliseSpec({ x: "a", series: [] }), null);
  const s = normaliseSpec({ id: 1, unit: "weird", x: ["a", "b"], series: [{ key: "k", label: "<b>", values: [1, "2"] }] });
  assert.equal(s.unit, "decimal");
  assert.deepEqual(s.series[0].values, [1, null]);
  assert.equal(s.series[0].label, "<b>");
});

test("buildChartModel: geometry, gaps, tooltips, legend and fixed colours", () => {
  const model = buildChartModel(spec(), { width: 452, height: 200 });
  assert.equal(model.width, 452);
  assert.equal(model.plot.left, 52);
  assert.equal(model.plot.right, 440);
  const accepted = model.series[0];
  // The gap on the 2nd splits the line: one run of length 1 draws no path.
  assert.equal(accepted.paths.length, 1);
  assert.match(accepted.paths[0], /^M\d/);
  assert.equal(accepted.points.length, 3);
  // 100% sits on the plot top, 0% on the bottom.
  const top = accepted.points.find((p) => p.value === 1);
  assert.equal(top.y, model.plot.top);
  const zero = model.series[1].points.find((p) => p.value === 0);
  assert.equal(zero.y, model.plot.bottom);
  assert.equal(accepted.points[0].text, "Accepted, 1 Dec: 50.0%");
  assert.deepEqual(model.legend.map((l) => l.label), ["Accepted", "Rejected"]);
  assert.equal(accepted.colour, SERIES_CLASSES[0]);
  assert.equal(model.series[1].colour, SERIES_CLASSES[1]);
  assert.deepEqual(model.yTicks.map((t) => t.label), ["0%", "25%", "50%", "75%", "100%"]);
  assert.equal(model.xTicks[0].label, "1 Dec");
});

test("one series has no legend; a single point is centred", () => {
  const model = buildChartModel(spec({ x: ["v1"], x_kind: "category", series: [{ key: "k", label: "Skill", values: [0.5] }] }), {
    width: 300,
    height: 150,
  });
  assert.deepEqual(model.legend, []);
  assert.equal(model.series[0].paths.length, 0);
  assert.equal(model.series[0].points[0].x, 52 + (300 - 52 - 12) / 2);
});

test("yTickLabel by unit", () => {
  assert.equal(yTickLabel(0.5, "percent"), "50%");
  assert.equal(yTickLabel(4, "count"), "4");
  assert.equal(yTickLabel(0.30000000000000004, "atr"), "0.3");
  assert.equal(yTickLabel(null, "atr"), "");
});

test("table sorting keeps blanks last in both directions and is stable", () => {
  const rows = [
    { index: 0, values: { rate: "0.5" } },
    { index: 1, values: { rate: "" } },
    { index: 2, values: { rate: "0.9" } },
    { index: 3, values: { rate: "0.5" } },
  ];
  assert.deepEqual(sortRows(rows, "rate", "number", "desc").map((r) => r.index), [2, 0, 3, 1]);
  assert.deepEqual(sortRows(rows, "rate", "number", "asc").map((r) => r.index), [0, 3, 2, 1]);
  const text = [
    { index: 0, values: { label: "gpt-b" } },
    { index: 1, values: { label: "Gpt-a" } },
    { index: 2, values: { label: "" } },
  ];
  assert.deepEqual(sortRows(text, "label", "text", "asc").map((r) => r.index), [1, 0, 2]);
  assert.equal(compareValues("2", "10", "number", "asc") < 0, true);
  assert.equal(parseNumber(" 3.5 "), 3.5);
  assert.equal(parseNumber("abc"), null);
  assert.equal(parseNumber(null), null);
});

test("sort direction cycles; numbers start with the highest", () => {
  assert.equal(nextDirection("none", "number"), "desc");
  assert.equal(nextDirection(null, "text"), "asc");
  assert.equal(nextDirection("descending", "number"), "asc");
  assert.equal(nextDirection("ascending", "text"), "desc");
});

test("only the metrics API paths are fetched", () => {
  assert.equal(isMetricsUrl("/api/metrics/dashboard?from=2026-12-01&model=openai_key%3Agpt-a"), true);
  assert.equal(isMetricsUrl("/api/metrics/models"), true);
  assert.equal(isMetricsUrl("https://evil.example/api/metrics/models"), false);
  assert.equal(isMetricsUrl("/api/metrics/../secrets"), false);
  assert.equal(isMetricsUrl("/api/chat/blocks/x"), false);
  assert.equal(isMetricsUrl(undefined), false);
});

test("chartsById merges dashboard and model bodies", () => {
  const map = chartsById([{ charts: [{ id: "a", n: 1 }, { id: "b" }] }, { charts: [{ id: "a", n: 2 }, { id: 3 }] }, null]);
  assert.deepEqual([...map.keys()], ["a", "b"]);
  assert.equal(map.get("a").n, 1);
});
