// Unit tests for the chat block helpers (URL checks, Open in workspace,
// chart mounting with an injected mount), the DOM allow-list walker (with a
// plain-object DOM), the API readers and the snapshot gating.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  chartData,
  chartSpec,
  destroyChartsIn,
  isBlockUrl,
  isStale,
  mountChartsIn,
  openInWorkspaceDetail,
} from "../../app/static/js/chat/blocks.js";
import {
  errorLink,
  formatLatency,
  formatUsage,
  modelLabel,
  readMessages,
  readModel,
  readSessionId,
  readSessions,
  summarizeArgs,
  warningLink,
} from "../../app/static/js/chat/format.js";
import { BLOCK_POLICY, MARKDOWN_POLICY, copyAllowed, isSafeHref } from "../../app/static/js/chat/sanitize.js";
import { dataUrlToPayload, modelHasVision, scaledSize, snapshotForTurn } from "../../app/static/js/chat/snapshot.js";

// --- block URLs and instruments -------------------------------------------

test("only same-origin block URLs are fetched", () => {
  assert.ok(isBlockUrl("/api/chat/blocks/b_12"));
  assert.ok(isBlockUrl("/api/chat/blocks/b_12/data"));
  assert.ok(isBlockUrl("/api/chat/blocks/b_12/data?chart=0"));
  for (const bad of [
    "https://evil.example/api/chat/blocks/1",
    "//evil.example/api/chat/blocks/1",
    "/api/chat/blocks/../../settings",
    "/api/chat/blocks/1\\..\\x",
    "javascript:alert(1)",
    "/api/chart/state",
    "/api/chat/blocks/",
    "/api/chat/blocks/a b",
    null,
    42,
  ]) {
    assert.equal(isBlockUrl(bad), false, String(bad));
  }
});

test("Open in workspace takes only a valid instrument", () => {
  assert.deepEqual(openInWorkspaceDetail({ symbol: "reliance", exchange: "nse", timeframe: "1h" }), {
    symbol: "RELIANCE",
    exchange: "NSE",
    timeframe: "1h",
  });
  assert.deepEqual(openInWorkspaceDetail({ symbol: "M&M", exchange: "NSE", timeframe: "75m" }).symbol, "M&M");
  assert.equal(openInWorkspaceDetail({ symbol: "<x>", exchange: "NSE" }), null);
  assert.equal(openInWorkspaceDetail({ symbol: "SBIN", exchange: "" }), null);
  // A junk timeframe is dropped, the instrument still opens.
  assert.equal(openInWorkspaceDetail({ symbol: "SBIN", exchange: "NSE", timeframe: "1h;drop" }).timeframe, "");
  assert.equal(openInWorkspaceDetail(null), null);
});

test("chartSpec reads the container's data attributes and refuses foreign data URLs", () => {
  const spec = chartSpec({ dataset: { dataUrl: "/api/chat/blocks/b1/data", symbol: "SBIN", exchange: "NSE", timeframe: "D", title: "SBIN D" } });
  assert.equal(spec.dataUrl, "/api/chat/blocks/b1/data");
  assert.equal(spec.title, "SBIN D");
  assert.deepEqual(spec.instrument, { symbol: "SBIN", exchange: "NSE", timeframe: "D" });
  assert.equal(chartSpec({ dataset: { dataUrl: "https://evil/x" } }).dataUrl, null);
});

test("chartData accepts a flat or nested body and fills the instrument", () => {
  const spec = chartSpec({ dataset: { symbol: "SBIN", exchange: "NSE", timeframe: "W" } });
  const flat = chartData({ bars: [{ time: 1 }] }, spec);
  assert.equal(flat.timeframe, "W");
  assert.equal(flat.symbol, "SBIN");
  assert.deepEqual(flat.annotations, []);
  const nested = chartData({ chart: { bars: [], timeframe: "D", annotations: [{ id: "a" }] } }, spec);
  assert.equal(nested.timeframe, "D");
  assert.equal(nested.annotations.length, 1);
  assert.equal(chartData({ rows: [] }, spec), null);
  assert.equal(chartData(null, spec), null);
});

function fakeChart(dataset) {
  return { dataset: { ...dataset }, querySelector: () => null };
}

test("mountChartsIn mounts each chart with its data and reports failures per chart", async () => {
  const good = fakeChart({ dataUrl: "/api/chat/blocks/b1/data", symbol: "SBIN", exchange: "NSE", timeframe: "D" });
  const empty = fakeChart({ dataUrl: "/api/chat/blocks/b2/data", symbol: "SBIN", exchange: "NSE", timeframe: "W" });
  const foreign = fakeChart({ dataUrl: "https://evil/x" });
  const root = { querySelectorAll: (sel) => (sel === "[data-chat-chart]" ? [good, empty, foreign] : []) };
  const fetched = [];
  const mounted = [];
  const destroyed = [];
  const result = await mountChartsIn(root, {
    doc: null,
    fetchJSON: async (url) => {
      fetched.push(url);
      return url.includes("b1") ? { bars: [{ time: 1, open: 1, high: 2, low: 0.5, close: 1.5 }] } : { bars: [] };
    },
    mount: (el, data) => {
      mounted.push({ el, data });
      return { destroy: () => destroyed.push(el) };
    },
  });
  assert.deepEqual(result, { mounted: 1, failed: 2, skipped: 0 });
  assert.deepEqual(fetched.sort(), ["/api/chat/blocks/b1/data", "/api/chat/blocks/b2/data"]);
  assert.equal(mounted.length, 1);
  assert.equal(mounted[0].el, good);
  assert.equal(mounted[0].data.timeframe, "D");
  assert.equal(mounted[0].data.symbol, "SBIN");
  assert.equal(good.dataset.mounted, "true");
  assert.equal(empty.dataset.mounted, "error");
  assert.equal(foreign.dataset.mounted, "error");
  // A second pass does not mount the same chart twice.
  const again = await mountChartsIn(root, { doc: null, fetchJSON: async () => ({ bars: [] }), mount: () => assert.fail("remounted") });
  assert.equal(again.mounted, 0);
  destroyChartsIn(root);
  assert.deepEqual(destroyed, [good]);
});

test("a chart that finishes after the log was cleared is destroyed, never kept", async () => {
  // Mounting resolves after the container left the page (a session switch).
  const el = { ...fakeChart({ dataUrl: "/api/chat/blocks/b9/data", symbol: "SBIN", exchange: "NSE", timeframe: "D" }), isConnected: true };
  const root = { querySelectorAll: () => [el] };
  const destroyed = [];
  const result = await mountChartsIn(root, {
    doc: null,
    fetchJSON: async () => ({ bars: [{ time: 1, open: 1, high: 2, low: 0.5, close: 1.5 }] }),
    mount: async () => {
      el.isConnected = false; // the log is cleared while the chart code loads
      return { destroy: () => destroyed.push("chart") };
    },
  });
  assert.deepEqual(result, { mounted: 0, failed: 0, skipped: 1 });
  assert.deepEqual(destroyed, ["chart"]);
  assert.notEqual(el.dataset.mounted, "true");
});

test("an aborted log skips the mount before any chart is created", async () => {
  const controller = new AbortController();
  const el = fakeChart({ dataUrl: "/api/chat/blocks/b8/data", symbol: "SBIN", exchange: "NSE", timeframe: "D" });
  const root = { querySelectorAll: () => [el] };
  const seen = [];
  const result = await mountChartsIn(root, {
    doc: null,
    signal: controller.signal,
    fetchJSON: async (_url, signal) => {
      seen.push(signal);
      controller.abort();
      return { bars: [{ time: 1, open: 1, high: 2, low: 0.5, close: 1.5 }] };
    },
    mount: () => assert.fail("mounted after the abort"),
  });
  assert.equal(seen[0], controller.signal); // the fetch gets the signal too
  assert.deepEqual(result, { mounted: 0, failed: 0, skipped: 1 });
  assert.equal(isStale(el, controller.signal), true);
  assert.equal(isStale({ isConnected: true }, undefined), false);
});

// --- allow-list walker -------------------------------------------------------

class FakeNode {
  constructor(tagName, attrs = {}, children = []) {
    this.nodeType = 1;
    this.tagName = tagName.toUpperCase();
    this.attributes = Object.entries(attrs).map(([name, value]) => ({ name, value }));
    this.childNodes = children;
  }
  setAttribute(name, value) {
    const found = this.attributes.find((a) => a.name === name);
    if (found) found.value = value;
    else this.attributes.push({ name, value });
  }
  getAttribute(name) {
    const found = this.attributes.find((a) => a.name === name);
    return found ? found.value : null;
  }
  append(node) {
    this.childNodes.push(node);
  }
}

const text = (value) => ({ nodeType: 3, nodeValue: value });
const fakeDoc = { createElement: (tag) => new FakeNode(tag), createTextNode: (value) => text(value) };

function serialize(node) {
  if (node.nodeType === 3) return node.nodeValue;
  const attrs = node.attributes.map((a) => ` ${a.name}="${a.value}"`).join("");
  const tag = node.tagName.toLowerCase();
  return `<${tag}${attrs}>${node.childNodes.map(serialize).join("")}</${tag}>`;
}

function clean(tree, policy) {
  const out = new FakeNode("div");
  copyAllowed({ childNodes: tree }, out, policy, fakeDoc);
  return out.childNodes.map(serialize).join("");
}

test("the walker drops scripts, handlers, styles and unsafe links", () => {
  const html = clean(
    [
      new FakeNode("script", {}, [text("alert(1)")]),
      new FakeNode("div", { class: "chat-tiles", onclick: "alert(1)", style: "color:red", "data-x": "1", "aria-label": "Tiles" }, [
        new FakeNode("a", { href: "javascript:alert(1)" }, [text("bad")]),
        new FakeNode("a", { href: "/workspace?symbol=SBIN" }, [text("good")]),
        new FakeNode("a", { href: "//evil.example/x" }, [text("protocol relative")]),
        new FakeNode("img", { src: "x", onerror: "alert(1)" }),
        new FakeNode("iframe", { src: "/" }),
        new FakeNode("button", { type: "submit", formaction: "/logout" }, [text("Open")]),
        new FakeNode("marquee", {}, [text("kept text")]),
      ]),
    ],
    BLOCK_POLICY,
  );
  assert.ok(!html.includes("script"), html);
  assert.ok(!html.includes("onclick"), html);
  assert.ok(!html.includes("onerror"), html);
  assert.ok(!html.includes("style="), html);
  assert.ok(!html.includes("javascript:"), html);
  assert.ok(!html.includes("evil.example"), html);
  assert.ok(!html.includes("<img"), html);
  assert.ok(!html.includes("<iframe"), html);
  assert.ok(!html.includes("formaction"), html);
  assert.ok(!html.includes("marquee"), html);
  assert.ok(html.includes("kept text"), html);
  assert.ok(html.includes('<a href="/workspace?symbol=SBIN" rel="noopener">good</a>'), html);
  assert.ok(html.includes('<button type="button">Open</button>'), html);
  assert.ok(html.includes('data-x="1"'), html);
  assert.ok(html.includes('aria-label="Tiles"'), html);
});

test("the markdown policy keeps only the renderer's tags and attributes", () => {
  const html = clean(
    [
      new FakeNode("p", {}, [new FakeNode("span", { class: "chat-ref", "data-ref": "tr_1", "data-evil": "1", onclick: "x" }, [text("tr_1")])]),
      new FakeNode("table", {}, [text("cell")]),
      new FakeNode("a", { href: "/settings" }, [text("link")]),
    ],
    MARKDOWN_POLICY,
  );
  assert.equal(html, '<p><span class="chat-ref" data-ref="tr_1">tr_1</span></p>celllink');
});

test("isSafeHref accepts same-origin paths only", () => {
  assert.ok(isSafeHref("/settings?tab=models"));
  for (const bad of ["javascript:alert(1)", "//evil", "/\\evil", "https://x", "data:text/html,x", " /x y"]) {
    assert.equal(isSafeHref(bad), false, bad);
  }
});

// --- API readers and labels ----------------------------------------------------

test("model info, labels and warning links", () => {
  const model = readModel({ provider: "chatgpt_plan", slug: "gpt-5.2", vision: true });
  assert.deepEqual(model, { provider: "chatgpt_plan", slug: "gpt-5.2", vision: true });
  assert.equal(modelLabel(model), "ChatGPT plan gpt-5.2");
  assert.equal(readModel({ provider: "openai_key", slug: "x", vision: "yes" }).vision, null);
  assert.equal(readModel(null), null);
  // Sign in with ChatGPT is on the Secrets tab; the Models tab has no sign-in control.
  assert.deepEqual(warningLink("not_signed_in"), { href: "/settings?tab=secrets", label: "Sign in" });
  assert.deepEqual(warningLink("credential_unavailable"), { href: "/settings?tab=secrets", label: "Sign in" });
  assert.equal(warningLink("image_not_attached"), null);
  assert.deepEqual(warningLink("no_vision"), { href: "/settings?tab=models", label: "Settings > Models" });
  assert.equal(warningLink("busy"), null);
  assert.equal(warningLink("session_expired"), null);
});

test("a plan usage limit error links to the API key form, never off-site", () => {
  const limit = {
    code: "plan_error",
    text: "Your ChatGPT plan has reached its usage limit.",
    action_href: "/settings?tab=models#openai-key-panel",
    action_label: "Add an OpenAI API key",
  };
  assert.deepEqual(errorLink(limit), { href: "/settings?tab=models#openai-key-panel", label: "Add an OpenAI API key" });
  // An action outside Settings (or protocol relative) is ignored for the code's own link.
  assert.deepEqual(errorLink({ ...limit, code: "model_error", action_href: "//evil.example/x" }), {
    href: "/settings?tab=models",
    label: "Settings > Models",
  });
  assert.equal(errorLink({ code: "plan_error", action_href: "https://evil.example", action_label: "x" }), null);
  assert.deepEqual(errorLink({ code: "not_signed_in" }), { href: "/settings?tab=secrets", label: "Sign in" });
  assert.equal(errorLink(null), null);
});

test("usage, latency and argument summaries", () => {
  assert.equal(formatUsage({ input_tokens: 1234, output_tokens: 56 }), "1,234 in / 56 out tokens");
  assert.equal(formatUsage({ total_tokens: 99 }), "99 tokens");
  assert.equal(formatUsage(null), "");
  assert.equal(formatLatency(820), "820 ms");
  assert.equal(formatLatency(1450), "1.4 s");
  assert.equal(formatLatency("x"), "");
  assert.equal(summarizeArgs({ symbol: "SBIN", timeframe: "D" }), '{"symbol":"SBIN","timeframe":"D"}');
  assert.ok(summarizeArgs("x".repeat(500)).length <= 120);
});

test("session and message readers tolerate the documented shapes", () => {
  assert.deepEqual(readSessions({ sessions: [{ id: 3, title: "", updated_at: "2026-12-20T10:00:00Z" }, { title: "no id" }] }), [
    { id: "3", title: "Untitled chat", updated: "2026-12-20T10:00:00Z" },
  ]);
  assert.equal(readSessionId({ id: "s1" }), "s1");
  assert.equal(readSessionId({ session: { id: 9 } }), "9");
  assert.equal(readSessionId({}), null);
  const [user, assistant] = readMessages({
    messages: [
      { id: 1, role: "user", content: "hi" },
      {
        id: 2,
        role: "assistant",
        text: "## Facts",
        model: { provider: "chatgpt_plan", slug: "gpt-5.2", vision: false },
        tools: [{ call_id: "c1", name: "detect_swings", args: { pivot: 3 }, ok: true, result_id: "tr_1", summary: "8 swings" }],
        blocks: [{ block_id: "b1", kind: "table", html_url: "/api/chat/blocks/b1" }],
        annotations: { created: ["a1"], rejected: [{ error: "price outside bar", hint: "use 2950.5" }] },
        usage: { input_tokens: 10, output_tokens: 5 },
        latency_ms: 900,
      },
    ],
  });
  assert.equal(user.role, "user");
  assert.equal(user.text, "hi");
  assert.equal(assistant.model.slug, "gpt-5.2");
  assert.equal(assistant.tools[0].result_id, "tr_1");
  assert.equal(assistant.tools[0].args_summary, '{"pivot":3}');
  assert.equal(assistant.blocks.length, 1);
  assert.deepEqual(assistant.created, ["a1"]);
  assert.equal(assistant.rejected.length, 1);
});

// --- snapshot gating -----------------------------------------------------------

test("an image is held back only for a model known to be blind", () => {
  assert.equal(modelHasVision({ vision: true }), true);
  assert.equal(modelHasVision({ vision: null }), false);
  assert.equal(modelHasVision({ vision: false }), false);
  assert.equal(modelHasVision(null), false);
  // No vision: nothing is captured (the document is never touched).
  assert.deepEqual(snapshotForTurn({ vision: false }, true, /** @type {any} */ (null)), { image: null, reason: "no_vision" });
  // Unknown image support: capture and let the server decide (here there is
  // no page to capture, so the capture itself fails, visibly).
  assert.match(String(snapshotForTurn(null, true, /** @type {any} */ (null)).reason), /^capture_failed/);
  assert.match(String(snapshotForTurn({ vision: null }, true, /** @type {any} */ (null)).reason), /^capture_failed/);
  assert.deepEqual(snapshotForTurn({ vision: true }, false, /** @type {any} */ (null)), { image: null, reason: null });
});

test("snapshot sizes and payloads", () => {
  assert.deepEqual(scaledSize(800, 400), { width: 800, height: 400 });
  assert.deepEqual(scaledSize(3200, 1600), { width: 1600, height: 800 });
  assert.deepEqual(dataUrlToPayload("data:image/png;base64,iVBORw0KGgo="), { mime_type: "image/png", data: "iVBORw0KGgo=" });
  assert.equal(dataUrlToPayload("data:image/svg+xml;base64,PHN2Zz4="), null);
  assert.equal(dataUrlToPayload("data:,"), null);
});
