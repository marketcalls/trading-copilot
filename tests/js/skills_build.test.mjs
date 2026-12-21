// Unit tests for the Skill-builder stream state, the SSE parsing it relies
// on, and the Skills URL rules (pure; fetch is a fake; no network).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { SSEParser, postSSE } from "../../app/static/js/chat/sse.js";
import {
  importFileError,
  isSafeId,
  safeVersion,
  skillEndpoints,
  skillIdFrom,
} from "../../app/static/js/skills/api.js";
import {
  MAX_LOG_CHARS,
  buildStatusText,
  initialBuildState,
  libraryUrl,
  plainNotes,
  reduceBuildEvent,
  replayText,
  toRate,
} from "../../app/static/js/skills/build_state.js";

function run(events) {
  return events.reduce(reduceBuildEvent, initialBuildState());
}

const STREAM = [
  "event: start\ndata: {\"run_id\": \"run-1\"}\n\n",
  "event: delta\ndata: {\"text\": \"Reading lessons. \"}\n\n",
  "event: tool_start\ndata: {\"name\": \"list_lessons\"}\n\n",
  "event: tool_end\ndata: {\"name\": \"list_lessons\"}\n\n",
  "event: draft\ndata: {\"skill_id\": \"sk-1\", \"skill_version_id\": \"sv-1\", \"version\": 1, \"title\": \"Weekly balance zones\"}\n\n",
  "event: replay\ndata: {\"skill_id\": \"sk-1\", \"skill_version_id\": \"sv-1\", \"version\": 1, \"pass_rate\": 0.72, \"lessons_passed\": 18, \"lessons_matched\": 25, \"lessons_skipped\": 2}\n\n",
  "event: done\ndata: {\"summary\": \"One draft.\", \"status\": \"complete\"}\n\n",
];

test("a full stream reduces to drafts, replays and a final status", () => {
  const parser = new SSEParser();
  // Feed in awkward chunks: the parser must carry partial lines over.
  const text = STREAM.join("");
  const events = [];
  for (let i = 0; i < text.length; i += 7) events.push(...parser.feed(text.slice(i, i + 7)));
  const state = run(events);
  assert.equal(state.status, "done");
  assert.equal(state.runId, "run-1");
  assert.equal(state.log, "Reading lessons. ");
  assert.equal(state.summary, "One draft.");
  assert.equal(state.drafts.length, 1);
  assert.deepEqual(state.drafts[0], {
    skillId: "sk-1",
    versionId: "sv-1",
    version: 1,
    title: "Weekly balance zones",
    isEdit: false,
  });
  assert.equal(state.replays.length, 1);
  assert.equal(
    replayText(state, state.replays[0]),
    "Weekly balance zones v1: pass rate 72% (18 of 25 matching lessons, 2 skipped).",
  );
  assert.match(buildStatusText(state), /Finished: 1 draft\./);
});

test("tool progress shows in the status line while running", () => {
  const state = run([
    { event: "start", data: {} },
    { event: "tool_start", data: { name: "run_replay" } },
  ]);
  assert.equal(buildStatusText(state), "Building skills: run replay...");
  const after = reduceBuildEvent(state, { event: "tool_end", data: { name: "run_replay" } });
  assert.match(buildStatusText(after), /0 drafts so far/);
});

test("a run_replay tool result counts as a replay", () => {
  const state = run([
    { event: "start", data: {} },
    {
      event: "tool_end",
      data: { name: "run_replay", result: { skill_version_id: "sv-9", version: 2, pass_rate: 55, previous_pass_rate: 0.6 } },
    },
  ]);
  assert.equal(state.replays.length, 1);
  assert.equal(state.replays[0].passRate, 0.55);
  assert.match(replayText(state, state.replays[0]), /Skill v2: pass rate 55%, previous version 60%\./);
});

test("repeated drafts and replays update in place", () => {
  const state = run([
    { event: "draft", data: { skill_id: "sk-1", title: "A", version: 1 } },
    { event: "skill_edit", data: { skill_id: "sk-1", title: "A", version: 2 } },
    { event: "replay", data: { skill_version_id: "sv-2", pass_rate: 0.4 } },
    { event: "replay", data: { skill_version_id: "sv-2", pass_rate: 0.8 } },
  ]);
  assert.equal(state.drafts.length, 1);
  assert.equal(state.drafts[0].version, 2);
  assert.equal(state.drafts[0].isEdit, true);
  assert.equal(state.replays.length, 1);
  assert.equal(state.replays[0].passRate, 0.8);
});

test("unsafe ids are dropped, unknown events ignored", () => {
  const state = run([
    { event: "draft", data: { skill_id: "../etc/passwd", title: "x" } },
    { event: "draft", data: { skill_id: "a b" } },
    { event: "replay", data: { skill_version_id: "<x>" } },
    { event: "mystery", data: { anything: true } },
  ]);
  assert.equal(state.drafts.length, 0);
  assert.equal(state.replays.length, 0);
  assert.equal(state.status, "idle");
});

test("errors and stopped runs are reported", () => {
  const failed = run([{ event: "start", data: {} }, { event: "error", data: { detail: "No model is set." } }]);
  assert.equal(failed.status, "error");
  assert.equal(buildStatusText(failed), "The builder run failed: No model is set.");
  const stopped = run([{ event: "start", data: {} }, { event: "done", data: { status: "stopped" } }]);
  assert.match(buildStatusText(stopped), /^Stopped\./);
  const plain = run([{ event: "error", data: "boom" }]);
  assert.equal(plain.error, "boom");
});

test("the builder log is capped", () => {
  const big = "x".repeat(MAX_LOG_CHARS);
  const state = run([
    { event: "delta", data: { text: big } },
    { event: "delta", data: { text: "tail" } },
  ]);
  assert.equal(state.log.length, MAX_LOG_CHARS);
  assert.ok(state.log.endsWith("tail"));
});

test("toRate scales percentages and rejects junk", () => {
  assert.equal(toRate(0.5), 0.5);
  assert.equal(toRate(50), 0.5);
  assert.equal(toRate(null), null);
  assert.equal(toRate("x"), null);
  assert.equal(toRate(true), null);
  assert.equal(toRate(-1), null);
});

test("postSSE sends the CSRF header and hands each event to the reducer", async () => {
  const calls = [];
  const body = new ReadableStream({
    start(controller) {
      const enc = new TextEncoder();
      for (const chunk of STREAM) controller.enqueue(enc.encode(chunk));
      controller.close();
    },
  });
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
  };
  let state = initialBuildState();
  await postSSE(skillEndpoints.build(), {}, {
    fetchImpl,
    csrfToken: "tok",
    onEvent: (event) => {
      state = reduceBuildEvent(state, event);
    },
  });
  assert.equal(calls[0].url, "/api/skills/build");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["X-CSRF-Token"], "tok");
  assert.equal(state.status, "done");
  assert.equal(state.drafts.length, 1);
});

test("postSSE rejects a JSON error answer with its detail", async () => {
  const fetchImpl = async () =>
    new Response(JSON.stringify({ detail: "A builder run is already going." }), {
      status: 409,
      headers: { "content-type": "application/json" },
    });
  await assert.rejects(
    postSSE("/api/skills/build", {}, { fetchImpl, csrfToken: "t", onEvent: () => {} }),
    /already going/,
  );
});

test("skill URLs accept only safe ids and numeric versions", () => {
  assert.equal(skillEndpoints.test("sk-1", 3), "/api/skills/sk-1/versions/3/test");
  assert.equal(skillEndpoints.approve("sk-1", "2"), "/api/skills/sk-1/versions/2/approve");
  assert.equal(skillEndpoints.reject("sk-1", 2), "/api/skills/sk-1/versions/2/reject");
  assert.equal(skillEndpoints.rollback("sk-1"), "/api/skills/sk-1/rollback");
  assert.equal(skillEndpoints.toggle("sk-1", true), "/api/skills/sk-1/enable");
  assert.equal(skillEndpoints.toggle("sk-1", false), "/api/skills/sk-1/disable");
  assert.equal(skillEndpoints.detail("sk-1", "1", "3"), "/skills/partials/detail/sk-1?from=1&to=3");
  assert.equal(skillEndpoints.detail("sk-1", "1&x=2", undefined), "/skills/partials/detail/sk-1");
  assert.throws(() => skillEndpoints.test("../x", 1));
  assert.throws(() => safeVersion("1/../2"));
  assert.throws(() => safeVersion(""));
  assert.equal(isSafeId("abc_DEF-1"), true);
  assert.equal(isSafeId("a/b"), false);
});

test("skillIdFrom reads the usual answer shapes", () => {
  assert.equal(skillIdFrom({ skill_id: "s1" }), "s1");
  assert.equal(skillIdFrom({ skill: { id: "s2" } }), "s2");
  assert.equal(skillIdFrom({ id: "s3" }), "s3");
  assert.equal(skillIdFrom({ skill_id: "../x" }), null);
  assert.equal(skillIdFrom(null), null);
});

test("importFileError checks type and size before uploading", () => {
  assert.match(importFileError(null), /Pick/);
  assert.match(importFileError({ name: "skill.tar", size: 10 }), /\.zip/);
  assert.match(importFileError({ name: "skill.zip", size: 0 }), /empty/);
  assert.match(importFileError({ name: "skill.zip", size: 300 * 1024 }), /larger/);
  assert.equal(importFileError({ name: "Skill.ZIP", size: 1000 }), "");
});

test("the done event's draft and replay lists are merged", () => {
  const state = run([
    { event: "start", data: { run_id: "r1" } },
    {
      event: "done",
      data: {
        status: "complete",
        summary: "ok",
        drafts: [{ skill_id: "sk-7", skill_version_id: 12, version: 1, title: "T", kind: "new" }],
        replays: [{ skill_version_id: 12, skill_id: "sk-7", version: 1, pass_rate: 0.5 }],
      },
    },
  ]);
  assert.equal(state.drafts.length, 1);
  assert.equal(state.drafts[0].versionId, "12");
  assert.equal(state.replays.length, 1);
  assert.equal(replayText(state, state.replays[0]), "T v1: pass rate 50%.");
  assert.equal(skillEndpoints.stopBuild("r1"), "/api/skills/build/runs/r1/stop");
});

// Acceptance fix D20: builder notes are shown as text, without Markdown markers.
test("plainNotes removes Markdown markers and keeps the words", () => {
  assert.equal(
    plainNotes("## Done\n**NSE weekly balance zones on closes (v1)**\n* `balance_min_touches` 3\nsee [lesson](/learning/x)"),
    "Done\nNSE weekly balance zones on closes (v1)\n- balance_min_touches 3\nsee lesson",
  );
  assert.equal(plainNotes("2 * 3 = 6, __kept__"), "2 * 3 = 6, kept");
  assert.equal(plainNotes(null), "");
  assert.equal(plainNotes("<b>x</b>"), "<b>x</b>"); // shown with textContent, so inert
});

// Acceptance fix D17: the library list is re-rendered with the page's filters only.
test("libraryUrl keeps only the library filters", () => {
  assert.equal(libraryUrl(""), "/skills/partials/library");
  assert.equal(
    libraryUrl("?status=active&q=weekly%20zones&evil=1&tag="),
    "/skills/partials/library?status=active&q=weekly+zones",
  );
  assert.ok(libraryUrl("?q=" + "x".repeat(500)).length < 140);
});

// Acceptance fix D18: the "Edit as a new version" form reads its parameters as a JSON object.
test("parseParams accepts a JSON object only", async () => {
  const { parseParams, skillEndpoints: ep } = await import("../../app/static/js/skills/api.js");
  assert.deepEqual(parseParams('{"balance_min_touches": 2}'), { params: { balance_min_touches: 2 } });
  assert.deepEqual(parseParams("  "), { params: {} });
  assert.ok("error" in parseParams("[1, 2]"));
  assert.ok("error" in parseParams("min touches 2"));
  assert.ok("error" in parseParams("null"));
  assert.equal(ep.editVersion("sk-1"), "/api/skills/sk-1/versions");
  assert.throws(() => ep.editVersion("../x"));
});
