// Unit tests for the Learning page's JSON calls (fetch is a fake; no network).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError, endpoints, errorMessage, requestJson, safeId } from "../../app/static/js/learning/api.js";

function fakeFetch(status, body, type = "application/json") {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    const text = typeof body === "string" ? body : JSON.stringify(body);
    return new Response(status === 204 ? null : text, { status, headers: { "content-type": type } });
  };
  return { impl, calls };
}

test("unsafe methods send the CSRF token and JSON body; GET does not", async () => {
  const post = fakeFetch(200, { ok: true });
  const result = await requestJson("/api/x", { method: "POST", body: { a: 1 }, fetchImpl: post.impl, token: "tok" });
  assert.deepEqual(result, { ok: true });
  const { init } = post.calls[0];
  assert.equal(init.method, "POST");
  assert.equal(init.headers["X-CSRF-Token"], "tok");
  assert.equal(init.headers["Content-Type"], "application/json");
  assert.equal(init.body, '{"a":1}');
  assert.equal(init.credentials, "same-origin");

  const get = fakeFetch(200, []);
  await requestJson("/api/y", { fetchImpl: get.impl, token: "tok" });
  assert.equal(get.calls[0].init.headers["X-CSRF-Token"], undefined);
});

test("204 resolves to null", async () => {
  const del = fakeFetch(204, "");
  assert.equal(await requestJson("/api/z", { method: "DELETE", fetchImpl: del.impl, token: "t" }), null);
});

test("errors carry the server's detail and status", async () => {
  const bad = fakeFetch(400, { detail: "a best practice needs evidence from at least 3 lessons" });
  await assert.rejects(
    requestJson("/api/x", { method: "POST", body: {}, fetchImpl: bad.impl, token: "t" }),
    (err) => err instanceof ApiError && err.status === 400 && /3 lessons/.test(err.message),
  );
});

test("errorMessage turns statuses into plain advice", () => {
  assert.match(errorMessage(403, { detail: "CSRF check failed" }), /out of date/);
  assert.match(errorMessage(401, null), /Log in again/);
  assert.match(errorMessage(409, null), /already decided/);
  assert.equal(errorMessage(422, { detail: [{ msg: "field required" }] }), "field required");
  assert.equal(errorMessage(500, null), "Request failed (500).");
  assert.equal(errorMessage(500, "<html>" + "x".repeat(400)), "Request failed (500).");
});

test("ids are checked before they reach a URL", () => {
  assert.equal(safeId("6a40-56e1_ab"), "6a40-56e1_ab");
  for (const bad of ["../etc", "a/b", "a?b", "", "a b", "x".repeat(81)]) {
    assert.throws(() => safeId(bad), ApiError, bad);
  }
  assert.equal(endpoints.approve("p1"), "/api/learning/proposals/p1/approve");
  assert.equal(endpoints.editApprove("p1"), "/api/learning/proposals/p1/edit-approve");
  assert.equal(endpoints.reject("p1"), "/api/learning/proposals/p1/reject");
  assert.equal(endpoints.bestPracticeToggle("b1", true), "/api/learning/best-practices/b1/enable");
  assert.equal(endpoints.bestPracticeToggle("b1", false), "/api/learning/best-practices/b1/disable");
  assert.equal(endpoints.memory("m1"), "/api/learning/memories/m1");
  assert.equal(endpoints.stopRun("r1"), "/api/learning/runs/r1/stop");
  assert.equal(endpoints.proposalCard("p1"), "/learning/partials/proposals/p1");
  assert.throws(() => endpoints.memory("../x"), ApiError);
});
