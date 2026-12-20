// Unit tests for the chat SSE parser and the POST stream reader (no network:
// fetch is a fake that returns a ReadableStream).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { MAX_EVENT_BYTES, SSEParser, StreamError, parseData, postSSE } from "../../app/static/js/chat/sse.js";

function feedAll(chunks) {
  const parser = new SSEParser();
  const events = [];
  for (const chunk of chunks) events.push(...parser.feed(chunk));
  events.push(...parser.end());
  return events;
}

test("parses named events with JSON data", () => {
  const events = feedAll(['event: start\ndata: {"message_id": 7}\n\nevent: delta\ndata: {"text":"Hi"}\n\n']);
  assert.equal(events.length, 2);
  assert.equal(events[0].event, "start");
  assert.deepEqual(events[0].data, { message_id: 7 });
  assert.equal(events[1].event, "delta");
  assert.deepEqual(events[1].data, { text: "Hi" });
});

test("events split across chunks at any byte are reassembled", () => {
  const stream = 'event: delta\ndata: {"text":"one two"}\n\nevent: done\ndata: {"message_id":1}\n\n';
  for (let cut = 1; cut < stream.length; cut++) {
    const events = feedAll([stream.slice(0, cut), stream.slice(cut)]);
    assert.equal(events.length, 2, `cut at ${cut}`);
    assert.deepEqual(events[0].data, { text: "one two" });
    assert.equal(events[1].event, "done");
  }
});

test("CRLF and lone CR line endings, including a CRLF split between chunks", () => {
  const crlf = feedAll(["event: delta\r\ndata: {\"text\":\"a\"}\r", "\n\r\n"]);
  assert.equal(crlf.length, 1);
  assert.deepEqual(crlf[0].data, { text: "a" });
  const cr = feedAll(['event: delta\rdata: {"text":"b"}\r\r']);
  assert.equal(cr.length, 1);
  assert.deepEqual(cr[0].data, { text: "b" });
});

test("comments are ignored, multi-line data joins with a newline", () => {
  const events = feedAll([": keep-alive\n\ndata: line one\ndata: line two\n\n"]);
  assert.equal(events.length, 1);
  assert.equal(events[0].event, "message");
  assert.equal(events[0].data, "line one\nline two");
});

test("a field with no space after the colon, and no colon at all", () => {
  const events = feedAll(["event:warning\ndata:{\"code\":\"no_vision\"}\n\n", "data\n\n"]);
  assert.equal(events[0].event, "warning");
  assert.deepEqual(events[0].data, { code: "no_vision" });
  // "data" with no colon is a data field with an empty value.
  assert.equal(events[1].data, "");
});

test("an event without its closing blank line is dropped at end of stream", () => {
  const events = feedAll(['event: delta\ndata: {"text":"cut"}\n']);
  assert.equal(events.length, 0);
});

test("non-JSON data is passed through as text", () => {
  assert.equal(parseData("not json"), "not json");
  assert.deepEqual(parseData('{"a":1}'), { a: 1 });
});

test("an oversized event is refused instead of buffering forever", () => {
  const parser = new SSEParser();
  assert.throws(() => parser.feed("data: " + "x".repeat(MAX_EVENT_BYTES + 10)), /too large/);
  // Many complete events in one big chunk are fine.
  const ok = new SSEParser();
  const one = `data: ${"y".repeat(1000)}\n\n`;
  assert.equal(ok.feed(one.repeat(3000)).length, 3000);
});

function streamResponse(chunks, { status = 200, type = "text/event-stream" } = {}) {
  const encoder = new TextEncoder();
  const body = new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(typeof c === "string" ? encoder.encode(c) : c);
      controller.close();
    },
  });
  return new Response(body, { status, headers: { "content-type": type } });
}

test("postSSE sends JSON with the CSRF header and delivers events in order", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    // A multi-byte character split across two chunks must decode intact.
    const bytes = new TextEncoder().encode('event: delta\ndata: {"text":"\u20b9 100"}\n\n');
    const cut = bytes.indexOf(0xe2) + 1;
    return streamResponse([bytes.slice(0, cut), bytes.slice(cut), 'event: done\ndata: {"message_id":3}\n\n']);
  };
  const seen = [];
  await postSSE("/api/chat/s1/messages", { text: "hi" }, {
    csrfToken: "token-for-test",
    fetchImpl,
    onEvent: (ev) => seen.push(ev),
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/chat/s1/messages");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["X-CSRF-Token"], "token-for-test");
  assert.equal(calls[0].init.headers["Content-Type"], "application/json");
  assert.equal(calls[0].init.headers.Accept, "text/event-stream");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.deepEqual(JSON.parse(calls[0].init.body), { text: "hi" });
  assert.deepEqual(seen.map((e) => e.event), ["delta", "done"]);
  assert.equal(seen[0].data.text, "\u20b9 100");
});

test("postSSE rejects a non-2xx answer with its JSON detail", async () => {
  const fetchImpl = async () =>
    new Response(JSON.stringify({ detail: "CSRF token missing" }), {
      status: 403,
      headers: { "content-type": "application/json" },
    });
  await assert.rejects(
    postSSE("/api/chat/s1/messages", {}, { csrfToken: "", fetchImpl, onEvent: () => {} }),
    (err) => err instanceof StreamError && err.status === 403 && err.message === "CSRF token missing",
  );
});

test("postSSE rejects an answer that is not an event stream", async () => {
  const fetchImpl = async () => streamResponse(["<html></html>"], { type: "text/html" });
  await assert.rejects(
    postSSE("/x", {}, { csrfToken: "", fetchImpl, onEvent: () => {} }),
    (err) => err instanceof StreamError && err.status === 200,
  );
});

test("postSSE passes the abort signal to fetch", async () => {
  const controller = new AbortController();
  let signal = null;
  const fetchImpl = async (_url, init) => {
    signal = init.signal;
    return streamResponse([]);
  };
  await postSSE("/x", {}, { csrfToken: "", fetchImpl, signal: controller.signal, onEvent: () => {} });
  assert.equal(signal, controller.signal);
});
