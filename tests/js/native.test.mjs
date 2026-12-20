// Unit tests for the pure workspace helpers (no DOM, no network).
// Run: node --test tests/js/  (tests/integration/test_workspace_js.py runs it
// from pytest when node is installed).

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  LABEL_SUFFIX,
  annotationToNative,
  buildDecisionPayload,
  buildEditPayload,
  cleanText,
  colorFor,
  comparablePoints,
  copilotMeta,
  editPoints,
  hintText,
  isVisibleOn,
  samePoints,
  snapTime,
} from "../../app/static/js/workspace/native.js";

const BAR_TIMES = [1000, 2000, 3000, 4000, 5000];

function annotation(overrides = {}) {
  return {
    id: "6f1c1f6e-1111-4c2b-9e8e-000000000001",
    tool: "hline",
    semantic: "resistance",
    author: "agent",
    status: "proposed",
    timeframe: "D",
    version: 3,
    label: "Swing high",
    note: null,
    visible_on: null,
    points: [{ time: 3000, price: 101.5, price_source: "snapped" }],
    ...overrides,
  };
}

test("snapTime picks the nearest bar time, ties to the earlier bar", () => {
  assert.equal(snapTime(BAR_TIMES, 2400), 2000);
  assert.equal(snapTime(BAR_TIMES, 2600), 3000);
  assert.equal(snapTime(BAR_TIMES, 2500), 2000);
  assert.equal(snapTime(BAR_TIMES, -50), 1000);
  assert.equal(snapTime(BAR_TIMES, 99999), 5000);
  assert.equal(snapTime([], 12.4), 12);
});

test("editPoints snaps times, keeps prices and sends no viewport fields", () => {
  const a = annotation({ tool: "trendline", points: [{ time: 1000, price: 1 }, { time: 4000, price: 2 }] });
  const dragged = {
    points: [{ time: 1900, price: 1.25 }, { time: 4100, price: 2.5 }],
    space: "viewport",
    viewportPoints: [{ x: 0.1, y: 0.2 }],
  };
  const points = editPoints(a, dragged, BAR_TIMES);
  assert.deepEqual(points, [
    { time: 2000, price: 1.25 },
    { time: 4000, price: 2.5 },
  ]);
  const body = buildEditPayload(a, points);
  assert.deepEqual(Object.keys(body).sort(), ["points", "version"]);
  assert.equal(body.version, 3);
  assert.ok(!JSON.stringify(body).includes("viewport"));
  assert.ok(!JSON.stringify(body).includes("space"));
});

test("a vertical line edit sends a null price", () => {
  const a = annotation({ tool: "vline", points: [{ time: 2000, price: null }] });
  assert.deepEqual(editPoints(a, { points: [{ time: 3100, price: 55 }] }, BAR_TIMES), [
    { time: 3000, price: null },
  ]);
});

test("samePoints tolerates pixel round-trip noise but not real moves", () => {
  const a = annotation();
  const base = comparablePoints(a, a.points);
  assert.ok(samePoints(base, [{ time: 3000, price: 101.5 + 1e-12 }]));
  assert.ok(!samePoints(base, [{ time: 3000, price: 101.6 }]));
  assert.ok(!samePoints(base, [{ time: 4000, price: 101.5 }]));
});

test("hline proposal maps to a dashed horizontal-line with an AI companion label", () => {
  const [line, label] = annotationToNative(annotation(), { theme: "light", editable: true });
  assert.equal(line.id, annotation().id);
  assert.equal(line.tool, "horizontal-line");
  assert.equal(line.style.lineStyle, "dashed");
  assert.match(line.style.color, /^rgba\(/);
  assert.deepEqual(line.points, [{ time: 3000, price: 101.5 }]);
  assert.equal(line.policy.editable, true);
  const meta = copilotMeta(line);
  assert.deepEqual(meta, {
    annotation_id: annotation().id,
    semantic: "resistance",
    author: "agent",
    status: "proposed",
    version: 3,
    timeframe: "D",
  });
  assert.equal(label.id, `${annotation().id}${LABEL_SUFFIX}`);
  assert.equal(label.tool, "text");
  assert.equal(label.text.value, "AI  Swing high");
  assert.equal(label.policy.editable, false);
  assert.equal(label.policy.selectable, false);
  assert.equal(copilotMeta(label), null);
});

test("accepted drawings are solid and carry no AI tag", () => {
  const [line, label] = annotationToNative(annotation({ status: "accepted" }), {
    theme: "dark",
    editable: true,
  });
  assert.equal(line.style.lineStyle, "solid");
  assert.equal(line.style.color, colorFor("resistance", "dark"));
  assert.equal(label.text.value, "Swing high");
});

test("rejected drawings are never editable", () => {
  const [line] = annotationToNative(annotation({ status: "rejected" }), { theme: "light", editable: true });
  assert.equal(line.policy.editable, false);
  assert.equal(line.style.lineStyle, "dotted");
});

test("tool mapping covers the phase three tool set", () => {
  const cases = {
    zone: ["rectangle", 2],
    trendline: ["trend-line", 2],
    ray: ["ray", 2],
    hline: ["horizontal-line", 1],
    vline: ["vertical-line", 1],
    text: ["text", 1],
    swing: ["copilot-swing", 1],
  };
  for (const [tool, [native, count]] of Object.entries(cases)) {
    const points = Array.from({ length: count }, (_, i) => ({ time: BAR_TIMES[i], price: tool === "vline" ? null : 10 + i }));
    const [drawing] = annotationToNative(annotation({ tool, points, label: tool === "swing" ? "hl" : "x" }), {
      theme: "light",
      editable: true,
      fallbackPrice: () => 42,
    });
    assert.equal(drawing.tool, native, tool);
    assert.equal(drawing.points.length, count, tool);
    assert.ok(drawing.points.every((p) => Number.isFinite(p.price)), tool);
  }
  const [swing] = annotationToNative(annotation({ tool: "swing", label: "hl" }), { theme: "light", editable: true });
  assert.equal(swing.props.swing, "HL");
  assert.equal(swing.props.ai, true);
  const [vline] = annotationToNative(annotation({ tool: "vline", points: [{ time: 2000, price: null }] }), {
    theme: "light",
    editable: true,
    fallbackPrice: () => 42,
  });
  assert.equal(vline.points[0].price, 42);
  assert.deepEqual(annotationToNative(annotation({ tool: "pitchfork" }), { theme: "light", editable: true }), []);
});

test("zones carry a filled rectangle and an inside label", () => {
  const a = annotation({
    tool: "zone",
    semantic: "demand",
    status: "edited",
    author: "agent",
    points: [{ time: 1000, price: 90 }, { time: 3000, price: 95 }],
  });
  const out = annotationToNative(a, { theme: "light", editable: false });
  assert.equal(out.length, 1);
  assert.equal(out[0].style.fill, true);
  assert.equal(out[0].text.value, "Swing high");
  assert.equal(out[0].text.position, "inside");
  assert.equal(out[0].policy.editable, false);
});

test("cleanText strips control characters and bounds length", () => {
  assert.equal(cleanText("a\u0000b\nc\u007f  d"), "a b c d");
  assert.equal(cleanText("<b>x</b>"), "<b>x</b>");
  assert.equal(cleanText("x".repeat(200), 10), "xxxxxxxxx...");
  assert.equal(cleanText(null), "");
});

test("visible_on null shows everywhere, a list only on those timeframes", () => {
  assert.ok(isVisibleOn({ visible_on: null }, "1h"));
  assert.ok(isVisibleOn({}, "W"));
  assert.ok(isVisibleOn({ visible_on: ["D", "W"] }, "W"));
  assert.ok(!isVisibleOn({ visible_on: ["D", "W"] }, "M"));
  assert.ok(!isVisibleOn({ visible_on: [] }, "D"));
});

test("decision payloads carry the version and a cleaned optional reason", () => {
  assert.deepEqual(buildDecisionPayload(annotation(), ""), { version: 3 });
  assert.deepEqual(buildDecisionPayload(annotation(), "  too\nwide "), { version: 3, reason: "too wide" });
});

test("hintText reads the server's nearest_bar_times objects", () => {
  const body = {
    detail: "anchor 1 time is not a bar",
    hints: {
      requested: { time: 3500, label: "2026-12-14 09:20 IST" },
      nearest_bar_times: [
        { time: 3000, label: "2026-12-14 09:15 IST" },
        { time: 4000, label: "2026-12-14 10:30 IST" },
      ],
    },
  };
  assert.equal(hintText(body), " Nearest bars: 2026-12-14 09:15 IST, 2026-12-14 10:30 IST.");
  // A price hint carries no bar times; nothing else is ever printed as an object.
  assert.equal(hintText({ hints: { bar: { high: 1, low: 0 } } }), "");
  assert.equal(hintText({}), "");
  assert.equal(hintText(null), "");
});
