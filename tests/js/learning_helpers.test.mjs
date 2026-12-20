// Unit tests for the Learning page helpers (validation, coercion, run events).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  EDITABLE_KINDS,
  LIMITS,
  coerceValue,
  findRun,
  initialRunState,
  parseRules,
  parseScope,
  TASK_TAGS,
  parseTopics,
  reduceRunEvent,
  runStatusText,
  toolLabel,
  validateBestPractice,
  validateEdit,
  validateMemoryFields,
  validateReason,
} from "../../app/static/js/learning/helpers.js";

test("topics: split on commas and newlines, trimmed, lower-case, unique", () => {
  assert.deepEqual(parseTopics(" EMA, daily\nema ,  Trend   Lines ,,"), ["ema", "daily", "trend lines"]);
  assert.deepEqual(parseTopics(""), []);
  assert.deepEqual(parseTopics(undefined), []);
});

test("rules: one per line, list markers dropped, blanks skipped", () => {
  assert.deepEqual(parseRules("- three touches\n\n2. weekly only\r\n* ignore wicks  "), [
    "three touches",
    "weekly only",
    "ignore wicks",
  ]);
});

test("coerceValue keeps the type of the reference value", () => {
  assert.deepEqual(coerceValue(3, "4"), { ok: true, value: 4 });
  assert.equal(coerceValue(3, "4.5").ok, false);
  assert.deepEqual(coerceValue(0.5, "0.25"), { ok: true, value: 0.25 });
  assert.equal(coerceValue(3, "abc").ok, false);
  assert.equal(coerceValue(3, "").ok, false);
  assert.deepEqual(coerceValue(true, "no"), { ok: true, value: false });
  assert.equal(coerceValue(true, "maybe").ok, false);
  assert.deepEqual(coerceValue(["M", "W"], "M, W, D"), { ok: true, value: ["M", "W", "D"] });
  assert.deepEqual(coerceValue([20, 50], "10, 20"), { ok: true, value: [10, 20] });
  assert.equal(coerceValue([20, 50], "10, x").ok, false);
  assert.deepEqual(coerceValue([{ name: "ema" }], '[{"name":"sma"}]'), { ok: true, value: [{ name: "sma" }] });
  assert.equal(coerceValue({ a: 1 }, "{bad").ok, false);
  assert.deepEqual(coerceValue("D", "W"), { ok: true, value: "W" });
  assert.deepEqual(coerceValue(null, "12"), { ok: true, value: 12 });
  assert.deepEqual(coerceValue(null, "true"), { ok: true, value: true });
});

test("memory edit: text and topics validated like the server", () => {
  const ok = validateEdit("memory", { title: "EMA", memory: "  uses 20/50   EMA ", topics: "ema, Daily" }, { memory: "old", text: "old" });
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.body, { title: "EMA", content: { memory: "uses 20/50 EMA", topics: ["ema", "daily"] } });

  const bad = validateEdit("memory", { title: "", memory: "x", topics: "a!" });
  assert.equal(bad.ok, false);
  assert.ok(bad.errors.title && bad.errors.memory && bad.errors.topics);

  const long = validateMemoryFields({ memory: "a".repeat(LIMITS.memory + 1), topics: "" });
  assert.ok(long.errors.memory);
  const many = validateMemoryFields({ memory: "fine text", topics: "a,b,c,d,e,f,g,h,i" });
  assert.ok(many.errors.topics);
});

test("best practice edit: at least one rule, limits on count and length", () => {
  const ok = validateEdit("best_practice", { title: "Balance", body: "Weekly", rules: "- three touches\n- both edges" }, { example_attachment_ids: ["a"] });
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.body.content, { example_attachment_ids: ["a"], body: "Weekly", rules: ["three touches", "both edges"] });
  assert.equal(validateEdit("best_practice", { title: "T", rules: "" }).ok, false);
  const tooMany = Array.from({ length: LIMITS.rules + 1 }, (_, i) => `rule ${i}`).join("\n");
  assert.ok(validateEdit("best_practice", { title: "T", rules: tooMany }).errors.rules);
  assert.ok(validateEdit("best_practice", { title: "T", rules: "x".repeat(LIMITS.rule + 1) }).errors.rules);

  const patch = validateBestPractice({ title: " Balance ", body: "b", rules: "one" });
  assert.deepEqual(patch, { ok: true, body: { title: "Balance", body: "b", rules: ["one"] } });
});

test("preference edit: one field per change, typed from the proposed value", () => {
  const content = { changes: { balance_min_touches: 4, topdown_stack: ["M", "W", "D"] } };
  const ok = validateEdit(
    "preference",
    { title: "Touches", "pref:balance_min_touches": "5", "pref:topdown_stack": "W, D, 1h" },
    content,
  );
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.body.content.changes, { balance_min_touches: 5, topdown_stack: ["W", "D", "1h"] });

  const bad = validateEdit("preference", { title: "Touches", "pref:balance_min_touches": "five" }, content);
  assert.equal(bad.ok, false);
  assert.ok(bad.errors["pref:balance_min_touches"]);

  assert.ok(validateEdit("preference", { title: "X" }, { changes: {} }).errors.form);
});

test("skill drafts and unknown kinds cannot be edited", () => {
  assert.ok(!EDITABLE_KINDS.includes("skill_draft"));
  const result = validateEdit("skill_draft", { title: "Skill" }, { name: "x" });
  assert.equal(result.ok, false);
  assert.ok(result.errors.form);
  assert.equal(validateEdit("other", { title: "x" }).ok, false);
});

test("a rejection needs a reason", () => {
  assert.equal(validateReason("   ").ok, false);
  assert.deepEqual(validateReason(" wrong timeframe "), { ok: true, reason: "wrong timeframe" });
  assert.equal(validateReason("x".repeat(LIMITS.reason + 1)).ok, false);
});

test("run events fold into state in the server's order", () => {
  const events = [
    { event: "start", data: { run_id: "r1", trigger: "button", model: null } },
    { event: "tool_start", data: { call_id: "c", name: "list_lessons", args_summary: "" } },
    { event: "tool_end", data: { call_id: "c", name: "list_lessons", ok: true, summary: "3" } },
    { event: "delta", data: { text: "Found " } },
    { event: "delta", data: { text: "one rule." } },
    { event: "proposal", data: { id: "p1", kind: "memory", title: "EMA" } },
    { event: "proposal", data: { id: "p1", kind: "memory", title: "EMA" } },
    { event: "mystery", data: { anything: true } },
    {
      event: "done",
      data: { run_id: "r1", status: "complete", summary: "Final summary.", proposals: [{ id: "p1" }, { id: "p2" }], lesson_ids: ["a", "b", "c"] },
    },
  ];
  let state = initialRunState();
  const seen = [];
  for (const e of events) {
    state = reduceRunEvent(state, e);
    seen.push(state.status);
  }
  assert.equal(seen[0], "running");
  assert.equal(state.status, "done");
  assert.equal(state.runId, "r1");
  assert.equal(state.summary, "Final summary.");
  assert.deepEqual(state.proposalIds, ["p1", "p2"]);
  assert.equal(state.lessons, 3);
  assert.match(runStatusText(state), /2 new proposals from 3 lessons/);
});

test("summary deltas accumulate until done replaces them", () => {
  let state = reduceRunEvent(initialRunState(), { event: "start", data: {} });
  state = reduceRunEvent(state, { event: "delta", data: { text: "a" } });
  state = reduceRunEvent(state, { event: "delta", data: { text: "b" } });
  assert.equal(state.summary, "ab");
  state = reduceRunEvent(state, { event: "tool_start", data: { name: "get_lesson" } });
  assert.match(runStatusText(state), /Reading a lesson/);
  state = reduceRunEvent(state, { event: "done", data: { status: "stopped" } });
  assert.equal(state.summary, "ab");
  assert.match(runStatusText(state), /stopped/);
});

test("reduceRunEvent does not mutate its input", () => {
  const before = initialRunState();
  const frozen = JSON.stringify(before);
  reduceRunEvent(before, { event: "proposal", data: { id: "x" } });
  assert.equal(JSON.stringify(before), frozen);
});

test("error events keep the server's text", () => {
  const state = reduceRunEvent(initialRunState(), { event: "error", data: { run_id: "r", code: "no_model", text: "No model for reflection." } });
  assert.equal(state.status, "error");
  assert.equal(runStatusText(state), "No model for reflection.");
  const bare = reduceRunEvent(initialRunState(), { event: "error", data: {} });
  assert.equal(bare.error, "The reflection run failed.");
});

test("tool labels are plain words; unknown tools are 'Working'", () => {
  assert.equal(toolLabel("propose_best_practice"), "Writing a best practice proposal");
  assert.equal(toolLabel("__proto__"), "Working");
  assert.equal(toolLabel("anything"), "Working");
});

test("findRun reads one run, a list or a wrapped list", () => {
  assert.deepEqual(findRun({ id: "r1", status: "running" }, "r1"), { id: "r1", status: "running" });
  assert.equal(findRun({ id: "r2" }, "r1"), null);
  assert.deepEqual(findRun({ runs: [{ id: "r0" }, { id: "r1" }] }, "r1"), { id: "r1" });
  assert.deepEqual(findRun([{ id: "r1" }], "r1"), { id: "r1" });
  assert.equal(findRun(null, "r1"), null);
});

test("coerceValue reads by the declared field type when the server sends one", () => {
  // JSON 4.0 arrives as the number 4; a float field must still accept 4.5.
  assert.deepEqual(coerceValue(4, "4.5", "float"), { ok: true, value: 4.5 });
  assert.deepEqual(coerceValue(1, "0.75", "float"), { ok: true, value: 0.75 });
  assert.equal(coerceValue(4, "4.5", "int").ok, false);
  assert.deepEqual(coerceValue(4, "5", "int"), { ok: true, value: 5 });
  assert.deepEqual(coerceValue(true, "off", "bool"), { ok: true, value: false });
  assert.deepEqual(coerceValue(["W"], "W, D", "list"), { ok: true, value: ["W", "D"] });
  assert.deepEqual(coerceValue([], '[{"name":"ema"}]', "json"), { ok: true, value: [{ name: "ema" }] });
  assert.deepEqual(coerceValue("pivot", "zigzag", "text"), { ok: true, value: "zigzag" });
  // An unknown type falls back to the old value's type.
  assert.equal(coerceValue(3, "4.5", "mystery").ok, false);
});

test("preference edit uses the declared types", () => {
  const content = { changes: { zigzag_pct: 4 } };
  const fields = { title: "Zigzag", "pref:zigzag_pct": "4.5" };
  assert.equal(validateEdit("preference", fields, content).ok, false);
  const ok = validateEdit("preference", fields, content, { zigzag_pct: "float" });
  assert.deepEqual(ok, { ok: true, body: { title: "Zigzag", content: { changes: { zigzag_pct: 4.5 } } } });
});

test("parseScope reads the scope inputs, or null when the form has none", () => {
  assert.equal(parseScope({ title: "x" }), null);
  const parsed = parseScope({
    scope_symbols: "reliance, TCS, reliance",
    scope_exchanges: "NSE",
    scope_timeframes: "W, D",
    scope_task_tags: "Balance Zone, swing",
  });
  assert.deepEqual(parsed, {
    scope: { symbols: ["RELIANCE", "TCS"], exchanges: ["NSE"], timeframes: ["W", "D"], task_tags: ["balance_zone", "swing"] },
    errors: {},
  });
  assert.ok(parseScope({ scope_symbols: "bad value!" }).errors.scope_symbols);
  assert.ok(TASK_TAGS.includes("balance_zone") && !TASK_TAGS.includes("swings"));
});

test("memory and best practice edits carry the scope; a preference never does", () => {
  const scopeFields = { scope_symbols: "", scope_exchanges: "", scope_timeframes: "D", scope_task_tags: "" };
  const memory = validateEdit("memory", { title: "T", memory: "uses 20/50 EMA", topics: "", ...scopeFields });
  assert.ok(memory.ok);
  assert.deepEqual(memory.body.scope, { symbols: [], exchanges: [], timeframes: ["D"], task_tags: [] });
  const bp = validateBestPractice({ title: "B", body: "", rules: "one", ...scopeFields });
  assert.ok(bp.ok);
  assert.deepEqual(bp.body.scope.timeframes, ["D"]);
  const pref = validateEdit(
    "preference",
    { title: "P", "pref:balance_min_touches": "3", ...scopeFields },
    { changes: { balance_min_touches: 2 } },
  );
  assert.ok(pref.ok);
  assert.equal(pref.body.scope, undefined);
});
