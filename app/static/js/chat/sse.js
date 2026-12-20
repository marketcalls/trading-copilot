// Server-sent events over a POST request.
//
// EventSource can only GET and cannot send the CSRF header, so a chat turn is
// a fetch() POST whose response body is read as a stream and parsed here.
// The parser follows the WHATWG event-stream rules that matter to us: "event"
// and "data" fields, multi-line data joined with "\n", comment lines starting
// with ":", CR, LF and CRLF line endings, and a blank line ending an event.
// Chunks can split anywhere (inside a field, inside a UTF-8 sequence), so the
// decoder runs in streaming mode and partial lines are carried over.
//
// No DOM here: the module is unit tested under node (tests/js/chat_sse.test.mjs).

/**
 * @typedef {{event: string, data: unknown, raw: string, id: string | null}} SSEEvent
 */

/** Largest buffered event we accept before giving up (a stuck or hostile stream). */
export const MAX_EVENT_BYTES = 2 * 1024 * 1024;

export class SSEParser {
  constructor() {
    this.buffer = "";
    this.eventName = "";
    this.dataLines = /** @type {string[]} */ ([]);
    this.lastId = /** @type {string | null} */ (null);
    // A chunk that ended in "\r" may be the first half of a CRLF pair.
    this.pendingCR = false;
  }

  /**
   * Feed decoded text; returns the events completed by it, in order.
   * @param {string} text
   * @returns {SSEEvent[]}
   */
  feed(text) {
    if (!text) return [];
    let chunk = text;
    if (this.pendingCR && chunk.startsWith("\n")) chunk = chunk.slice(1);
    this.pendingCR = false;
    this.buffer += chunk;
    const events = [];
    let start = 0;
    for (let i = 0; i < this.buffer.length; i++) {
      const ch = this.buffer[i];
      if (ch !== "\n" && ch !== "\r") continue;
      const line = this.buffer.slice(start, i);
      if (ch === "\r") {
        if (i + 1 < this.buffer.length) {
          if (this.buffer[i + 1] === "\n") i++;
        } else {
          this.pendingCR = true;
        }
      }
      start = i + 1;
      const done = this.line(line);
      if (done) events.push(done);
    }
    this.buffer = this.buffer.slice(start);
    // Only the unfinished line and the pending event's data count: a large
    // chunk of many complete events is fine.
    const pending = this.buffer.length + this.dataLines.reduce((n, d) => n + d.length, 0);
    if (pending > MAX_EVENT_BYTES) {
      this.buffer = "";
      this.resetEvent();
      throw new Error("Event stream event too large");
    }
    return events;
  }

  /**
   * End of stream: an event without its closing blank line is dropped, as the
   * spec says, so a cut connection never yields half an event.
   * @returns {SSEEvent[]}
   */
  end() {
    this.buffer = "";
    this.resetEvent();
    return [];
  }

  resetEvent() {
    this.eventName = "";
    this.dataLines = [];
  }

  /**
   * @param {string} line
   * @returns {SSEEvent | null}
   */
  line(line) {
    if (line === "") return this.dispatch();
    if (line.startsWith(":")) return null;
    const colon = line.indexOf(":");
    let field = line;
    let value = "";
    if (colon >= 0) {
      field = line.slice(0, colon);
      value = line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
    }
    if (field === "event") this.eventName = value;
    else if (field === "data") this.dataLines.push(value);
    else if (field === "id" && !value.includes("\0")) this.lastId = value;
    // "retry" and unknown fields are ignored: we never reconnect a POST.
    return null;
  }

  /** @returns {SSEEvent | null} */
  dispatch() {
    if (!this.dataLines.length) {
      this.resetEvent();
      return null;
    }
    const raw = this.dataLines.join("\n");
    const event = this.eventName || "message";
    this.resetEvent();
    return { event, data: parseData(raw), raw, id: this.lastId };
  }
}

/**
 * Event data is JSON by contract; anything else is passed through as text so
 * one malformed event cannot end the turn.
 * @param {string} raw
 */
export function parseData(raw) {
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

/** Error from the POST itself (before any event arrived). */
export class StreamError extends Error {
  /**
   * @param {string} message
   * @param {number} status
   * @param {unknown} body
   */
  constructor(message, status, body) {
    super(message);
    this.name = "StreamError";
    this.status = status;
    this.body = body;
  }
}

function csrfFromDocument() {
  if (typeof document === "undefined") return "";
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

async function errorFrom(response) {
  let body = null;
  let message = `${response.status} ${response.statusText || ""}`.trim();
  try {
    const type = response.headers.get("content-type") || "";
    if (type.includes("application/json")) {
      body = await response.json();
      const detail = body && (body.detail ?? body.error ?? body.text);
      if (typeof detail === "string") message = detail;
      else if (detail && typeof detail.message === "string") message = detail.message;
    }
  } catch {
    // Keep the status line.
  }
  return new StreamError(message, response.status, body);
}

/**
 * POST JSON and call `onEvent` for every server-sent event in the answer.
 * Resolves when the stream ends; rejects with StreamError when the server
 * answers with a non-2xx status or no event stream, and with the abort
 * reason when `signal` fires.
 *
 * @param {string} url
 * @param {unknown} body
 * @param {{
 *   onEvent: (event: SSEEvent) => void,
 *   signal?: AbortSignal,
 *   csrfToken?: string,
 *   fetchImpl?: typeof fetch,
 * }} options
 */
export async function postSSE(url, body, options) {
  const fetchImpl = options.fetchImpl || globalThis.fetch.bind(globalThis);
  const headers = {
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    "X-CSRF-Token": options.csrfToken ?? csrfFromDocument(),
  };
  const response = await fetchImpl(url, {
    method: "POST",
    credentials: "same-origin",
    headers,
    body: JSON.stringify(body),
    signal: options.signal,
    cache: "no-store",
  });
  if (!response.ok) throw await errorFrom(response);
  const type = response.headers.get("content-type") || "";
  if (!type.includes("text/event-stream") || !response.body) {
    throw await errorFrom(response);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SSEParser();
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      for (const event of parser.feed(decoder.decode(value, { stream: true }))) {
        options.onEvent(event);
      }
    }
    for (const event of parser.feed(decoder.decode())) options.onEvent(event);
    parser.end();
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Already released by a cancelled read.
    }
  }
}
