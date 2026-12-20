// Unit tests for the skill version diff helper (pure; no DOM).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_LCS_CELLS,
  diffSummary,
  diffVersions,
  findVersion,
  lineDiff,
  splitRows,
  stableJson,
  versionLines,
} from "../../app/static/js/skills/diff.js";

const V1 = {
  version: 1,
  status: "superseded",
  description: "Mark weekly balance zones.\nUse closes only.",
  triggers: { symbols: ["RELIANCE"], exchanges: [], timeframes: ["W"], task_tags: ["balance_zone"], phrases: [] },
  steps: [
    { text: "Load weekly bars", tool: null, params: null },
    { text: "Find balance zones", tool: "find_balance_zones", params: { min_bars: 6, touches: 3 } },
  ],
  params: { "find_balance_zones.min_bars": "6", "find_balance_zones.touches": "3" },
};

const V2 = {
  ...V1,
  version: 2,
  status: "draft",
  description: "Mark weekly balance zones.\nUse closes only.",
  triggers: { ...V1.triggers, timeframes: ["W", "D"] },
  steps: [
    { text: "Load weekly bars", tool: null, params: null },
    { text: "Find balance zones", tool: "find_balance_zones", params: { touches: 4, min_bars: 6 } },
    { text: "Draw the zone", tool: "draw_zone", params: null },
  ],
  params: { "find_balance_zones.min_bars": "6", "find_balance_zones.touches": "4" },
};

test("stableJson sorts keys so equal params print the same", () => {
  assert.equal(stableJson({ b: 1, a: [2, { d: 1, c: 2 }] }), '{"a":[2,{"c":2,"d":1}],"b":1}');
  assert.equal(stableJson(undefined), "null");
});

test("versionLines builds one line list per section", () => {
  const lines = versionLines(V1);
  assert.deepEqual(lines.description, ["Mark weekly balance zones.", "Use closes only."]);
  assert.deepEqual(lines.triggers, ["Symbols: RELIANCE", "Timeframes: W", "Task tags: balance_zone"]);
  assert.deepEqual(lines.steps, [
    "1. Load weekly bars",
    '2. Find balance zones [find_balance_zones {"min_bars":6,"touches":3}]',
  ]);
  assert.deepEqual(lines.params, ["find_balance_zones.min_bars = 6", "find_balance_zones.touches = 3"]);
});

test("versionLines tolerates missing or odd fields", () => {
  const lines = versionLines({ steps: ["just text", 5, null], params: [1, 2] });
  assert.deepEqual(lines.description, []);
  assert.deepEqual(lines.triggers, ["Every chart"]);
  assert.deepEqual(lines.steps, ["1. just text", "2. ", "3. "]);
  assert.deepEqual(lines.params, []);
  assert.deepEqual(versionLines(null).triggers, ["Every chart"]);
});

test("lineDiff keeps common lines and orders deletions before additions", () => {
  assert.deepEqual(lineDiff(["a", "b", "c"], ["a", "x", "c", "d"]), [
    { op: "same", text: "a" },
    { op: "del", text: "b" },
    { op: "add", text: "x" },
    { op: "same", text: "c" },
    { op: "add", text: "d" },
  ]);
  assert.deepEqual(lineDiff([], []), []);
  assert.deepEqual(lineDiff(["a"], []), [{ op: "del", text: "a" }]);
});

test("lineDiff falls back to remove-all then add-all on huge input", () => {
  const size = Math.ceil(Math.sqrt(MAX_LCS_CELLS)) + 1;
  const a = Array.from({ length: size }, (_, i) => `a${i}`);
  const b = Array.from({ length: size }, (_, i) => `b${i}`);
  const rows = lineDiff(a, b);
  assert.equal(rows.length, size * 2);
  assert.equal(rows[0].op, "del");
  assert.equal(rows[size].op, "add");
});

test("diffVersions reports which sections changed", () => {
  const result = diffVersions(V1, V2);
  const changed = Object.fromEntries(result.sections.map((s) => [s.key, s.changed]));
  assert.deepEqual(changed, { description: false, triggers: true, steps: true, params: true });
  assert.equal(result.changed, 3);
  const steps = result.sections.find((s) => s.key === "steps");
  assert.deepEqual(
    steps.rows.map((r) => r.op),
    ["same", "del", "add", "add"],
  );
  assert.match(diffSummary(result, 1, 2), /v1 to v2: changes in triggers, steps, tool parameters\./);
});

test("diffVersions of a version with itself has no changes", () => {
  const result = diffVersions(V2, V2);
  assert.equal(result.changed, 0);
  assert.match(diffSummary(result, 2, 2), /compared with itself/);
  assert.match(diffSummary(diffVersions(V1, { ...V1, version: 3 }), 1, 3), /No differences/);
});

test("splitRows pairs deleted and added runs side by side", () => {
  const rows = lineDiff(["a", "b", "c", "z"], ["a", "x", "y", "z"]);
  assert.deepEqual(splitRows(rows), [
    { left: { op: "same", text: "a" }, right: { op: "same", text: "a" } },
    { left: { op: "del", text: "b" }, right: { op: "add", text: "x" } },
    { left: { op: "del", text: "c" }, right: { op: "add", text: "y" } },
    { left: { op: "same", text: "z" }, right: { op: "same", text: "z" } },
  ]);
  assert.deepEqual(splitRows([{ op: "add", text: "n" }]), [{ left: null, right: { op: "add", text: "n" } }]);
});

test("hostile text stays plain text in the diff rows", () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const result = diffVersions(V1, { ...V1, description: hostile });
  const desc = result.sections.find((s) => s.key === "description");
  assert.ok(desc.rows.some((r) => r.op === "add" && r.text === hostile));
});

test("findVersion matches by number only", () => {
  assert.equal(findVersion([V1, V2], "2"), V2);
  assert.equal(findVersion([V1, V2], 1), V1);
  assert.equal(findVersion([V1, V2], "1.5"), null);
  assert.equal(findVersion([V1, V2], "x"), null);
  assert.equal(findVersion(null, 1), null);
});

test("a renamed version shows a changed title line", () => {
  const result = diffVersions({ ...V1, title: "Old" }, { ...V1, title: "New" });
  const desc = result.sections.find((s) => s.key === "description");
  assert.deepEqual(
    desc.rows.filter((r) => r.op !== "same"),
    [
      { op: "del", text: "Title: Old" },
      { op: "add", text: "Title: New" },
    ],
  );
});
