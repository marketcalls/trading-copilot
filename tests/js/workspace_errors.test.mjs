// Failed bar loads in the Workspace chart (acceptance fix D8).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError, BROKER_SESSION_TEXT, failureNotice } from "../../app/static/js/workspace/api.js";

test("an expired broker session reads as one sentence with a Data check link", () => {
  const err = new ApiError(BROKER_SESSION_TEXT, 502, {
    detail: BROKER_SESSION_TEXT,
    error_type: "broker_session_expired",
  });
  const notice = failureNotice("Bars could not be loaded", err);
  assert.equal(notice.text, "Bars could not be loaded: OpenAlgo broker session expired: log in to OpenAlgo again.");
  assert.deepEqual(notice.link, { href: "/data-check", label: "Open Data check" });
});

test("a raw broker auth JSON from an older server is replaced, not shown", () => {
  const raw =
    'HTTP 500: {"message":"Error fetching historical data: API Error: Incorrect `api_key` or `access_token`.","status":"error"}';
  const notice = failureNotice("Older bars could not be loaded", new ApiError(raw, 502, { detail: raw }));
  assert.ok(!notice.text.includes("{"));
  assert.match(notice.text, /broker session expired/);
  assert.equal(notice.link?.href, "/data-check");
});

test("other failures keep their message and have no link", () => {
  const notice = failureNotice("Bars could not be loaded", new ApiError("OpenAlgo did not answer", 502, {}));
  assert.equal(notice.text, "Bars could not be loaded: OpenAlgo did not answer");
  assert.equal(notice.link, null);
  assert.equal(failureNotice("Bars could not be loaded", "boom").text, "Bars could not be loaded: boom");
});
