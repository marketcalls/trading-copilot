// Unit tests for the pure workspace helpers (no DOM, no network).
// Run: node --test tests/js/  (tests/integration/test_workspace_js.py runs it
// from pytest when node is installed).

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  LABEL_SUFFIX,
  anchorMoved,
  annotationToNative,
  buildDecisionPayload,
  buildEditPayload,
  cleanText,
  comparablePoints,
  copilotMeta,
  editPoints,
  hintText,
  isDeleted,
  isVisibleOn,
  samePoints,
  snapTime,
  swingOf,
} from "../../app/static/js/workspace/native.js";
import { plottable } from "../../app/static/js/workspace/indicators.js";

const BAR_TIMES = [1000, 2000, 3000, 4000, 5000];
const ID = "6f1c1f6e-1111-4c2b-9e8e-000000000001";

/** A server drawing set in the shape adapter.to_native returns. */
function serverSet(overrides = {}, theme = "light") {
  const color = theme === "dark" ? "rgba(248, 113, 113, 0.75)" : "rgba(185, 28, 28, 0.75)";
  return {
    native: {
      id: ID,
      tool: "horizontal-line",
      points: [{ time: 3000, price: 101.5 }],
      paneIndex: 0,
      zIndex: 1,
      style: { color, lineWidth: 1.5, lineStyle: "dashed", showLabels: true },
      props: {
        copilot: {
          annotation_id: ID,
          semantic: "resistance",
          author: "agent",
          status: "proposed",
          version: 3,
          timeframe: "D",
          role: "drawing",
        },
      },
      policy: { editable: true, selectable: true },
      visible: true,
      ...overrides,
    },
    companions: [
      {
        id: `${ID}${LABEL_SUFFIX}`,
        tool: "text",
        points: [{ time: 3000, price: 101.5 }],
        style: { color },
        text: { value: "AI: Swing high", color },
        paneIndex: 0,
        zIndex: 2,
        policy: { selectable: false, editable: false, listed: false },
        props: { copilot: { annotation_id: ID, role: "label" } },
        visible: true,
      },
    ],
  };
}

function annotation(overrides = {}) {
  const light = serverSet();
  return {
    id: ID,
    tool: "hline",
    semantic: "resistance",
    author: "agent",
    status: "proposed",
    timeframe: "D",
    version: 3,
    label: "Swing high",
    note: null,
    visible_on: null,
    deleted: false,
    points: [{ time: 3000, price: 101.5, price_source: "snapped" }],
    native: light.native,
    companions: light.companions,
    native_themes: { light, dark: serverSet({}, "dark") },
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

test("editPoints sends moved anchors raw and untouched anchors as stored", () => {
  const a = annotation({
    tool: "trendline",
    points: [
      { time: 1000, price: 1, price_source: "tool" },
      { time: 4000, price: 2, price_source: "tool" },
    ],
  });
  const rendered = [{ time: 1000, price: 1 }, { time: 4000, price: 2 }];
  const dragged = {
    points: [{ time: 1000, price: 1 + 1e-12 }, { time: 4100.4, price: 2.5 }],
    space: "viewport",
    viewportPoints: [{ x: 0.1, y: 0.2 }],
  };
  const points = editPoints(a, dragged, rendered, { times: BAR_TIMES, tickSize: 0.05 });
  assert.deepEqual(points, [
    { time: 1000, price: 1 },
    { time: 4100, price: 2.5 },
  ]);
  const body = buildEditPayload(a, points);
  assert.deepEqual(Object.keys(body).sort(), ["points", "version"]);
  assert.equal(body.version, 3);
  assert.ok(!JSON.stringify(body).includes("viewport"));
  assert.ok(!JSON.stringify(body).includes("space"));
});

test("an anchor older than the loaded bars is never pulled onto the oldest bar", () => {
  // Review finding: points [{1000,100},{5000,110}], loaded bars 3000..6000,
  // only the second handle moved. The first anchor must keep time 1000.
  const a = annotation({
    tool: "trendline",
    points: [
      { time: 1000, price: 100, price_source: "tool" },
      { time: 5000, price: 110, price_source: "tool" },
    ],
  });
  const loaded = [3000, 4000, 5000, 6000];
  const rendered = [{ time: 1000, price: 100 }, { time: 5000, price: 110 }];
  const dragged = { points: [{ time: 1000, price: 100 }, { time: 5000, price: 112 }] };
  assert.deepEqual(editPoints(a, dragged, rendered, { times: loaded, tickSize: 0.05 }), [
    { time: 1000, price: 100 },
    { time: 5000, price: 112 },
  ]);
  // A handle pushed past the newest bar is sent raw (the server refuses it
  // with a message) instead of being clamped onto the last bar.
  const pushed = { points: [{ time: 1000, price: 100 }, { time: 9000, price: 111 }] };
  assert.deepEqual(editPoints(a, pushed, rendered, { times: loaded, tickSize: 0.05 })[1], {
    time: 9000,
    price: 111,
  });
  // A jitter drag of the whole line below half a tick changes nothing.
  const jitter = { points: [{ time: 1000, price: 100.01 }, { time: 5000, price: 110.01 }] };
  const sent = editPoints(a, jitter, rendered, { times: loaded, tickSize: 0.05 });
  assert.ok(samePoints(sent, comparablePoints(a, a.points)));
});

test("anchorMoved treats a move within the same loaded bar as unchanged time", () => {
  assert.equal(anchorMoved({ time: 3100, price: 10 }, { time: 3000, price: 10 }, { times: BAR_TIMES }), false);
  assert.equal(anchorMoved({ time: 3600, price: 10 }, { time: 3000, price: 10 }, { times: BAR_TIMES }), true);
  // Outside the loaded bars only an exact time counts as unchanged.
  assert.equal(anchorMoved({ time: 600, price: 10 }, { time: 500, price: 10 }, { times: BAR_TIMES }), true);
  assert.equal(anchorMoved({ time: 3000, price: 10.2 }, { time: 3000, price: 10 }, { tickSize: 0.05 }), true);
  assert.equal(anchorMoved({ time: 3000, price: 99 }, { time: 3000, price: 10 }, { vline: true }), false);
});

test("a vertical line edit sends a null price", () => {
  const a = annotation({ tool: "vline", points: [{ time: 2000, price: 55 }] });
  assert.deepEqual(editPoints(a, { points: [{ time: 3100, price: 55 }] }, [{ time: 2000, price: 55 }]), [
    { time: 3100, price: null },
  ]);
});

test("samePoints tolerates pixel round-trip noise but not real moves", () => {
  const a = annotation();
  const base = comparablePoints(a, a.points);
  assert.ok(samePoints(base, [{ time: 3000, price: 101.5 + 1e-12 }]));
  assert.ok(!samePoints(base, [{ time: 3000, price: 101.6 }]));
  assert.ok(!samePoints(base, [{ time: 4000, price: 101.5 }]));
});

test("the browser renders the server drawing as is, narrowing only editability", () => {
  const [line, label] = annotationToNative(annotation(), { theme: "light", editable: true });
  assert.equal(line.id, ID);
  assert.equal(line.tool, "horizontal-line");
  assert.equal(line.style.lineStyle, "dashed");
  assert.equal(line.style.color, annotation().native_themes.light.native.style.color);
  assert.deepEqual(line.points, [{ time: 3000, price: 101.5 }]);
  assert.deepEqual(line.policy, { editable: true, selectable: true });
  assert.equal(copilotMeta(line).annotation_id, ID);
  assert.equal(label.id, `${ID}${LABEL_SUFFIX}`);
  assert.equal(label.text.value, "AI: Swing high");
  assert.deepEqual(label.policy, { selectable: false, editable: false, listed: false });
  // Off its own timeframe (or read-only) it still selects but never drags.
  const [locked] = annotationToNative(annotation(), { theme: "light", editable: false });
  assert.deepEqual(locked.policy, { editable: false, selectable: true });
  // The source object is never mutated.
  assert.deepEqual(annotation().native.policy, { editable: true, selectable: true });
});

test("the theme picks the server's drawing set for that theme", () => {
  const [light] = annotationToNative(annotation(), { theme: "light", editable: true });
  const [dark] = annotationToNative(annotation(), { theme: "dark", editable: true });
  assert.notEqual(light.style.color, dark.style.color);
  assert.equal(dark.style.color, annotation().native_themes.dark.native.style.color);
});

test("a drawing the server marks not editable stays locked", () => {
  const set = serverSet({ policy: { editable: false, selectable: true }, style: { lineStyle: "dotted" } });
  const a = annotation({ status: "rejected", native_themes: { light: set, dark: set } });
  const [line] = annotationToNative(a, { theme: "light", editable: true });
  assert.equal(line.policy.editable, false);
  assert.equal(line.visible, true);
});

test("without server drawings nothing is rendered (one mapping only)", () => {
  const bare = annotation({ native: undefined, companions: undefined, native_themes: undefined });
  assert.deepEqual(annotationToNative(bare, { theme: "light", editable: true }), []);
  assert.deepEqual(annotationToNative(annotation({ tool: "pitchfork" }), { theme: "light", editable: true }), []);
});

test("a vertical line without a stored price borrows the bar close", () => {
  const set = serverSet({ tool: "vertical-line", points: [{ time: 2000, price: 0 }] });
  const a = annotation({
    tool: "vline",
    points: [{ time: 2000, price: null }],
    native_themes: { light: { native: set.native, companions: [] }, dark: { native: set.native, companions: [] } },
  });
  const [vline] = annotationToNative(a, { theme: "light", editable: true, fallbackPrice: () => 42 });
  assert.equal(vline.points[0].price, 42);
});

test("swingOf reads the string the server sets and defaults to SH", () => {
  assert.equal(swingOf({ props: { swing: "LL" } }), "LL");
  assert.equal(swingOf({ props: { swing: "hl" } }), "HL");
  assert.equal(swingOf({ props: { swing: { label: "LL", side: "low" } } }), "SH");
  assert.equal(swingOf({ props: {} }), "SH");
  assert.equal(swingOf(null), "SH");
});

test("deleted annotations are recognised from the server's boolean", () => {
  assert.equal(isDeleted({ deleted: true }), true);
  assert.equal(isDeleted({ deleted_at: "2026-01-01T00:00:00" }), true);
  assert.equal(isDeleted({ deleted: false }), false);
  assert.equal(isDeleted(null), false);
});

test("state outputs and raw signals never go on the price pane", () => {
  assert.equal(plottable({ kind: "line", pane: "overlay", value_kind: "price" }), true);
  assert.equal(plottable({ kind: "markers", pane: "overlay", value_kind: "price" }), true);
  assert.equal(plottable({ kind: "markers", pane: "overlay", value_kind: "signal" }), false);
  assert.equal(plottable({ kind: "state", pane: "overlay" }), false);
  assert.equal(plottable({ kind: "markers", pane: "pane", value_kind: "signal" }), true);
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
