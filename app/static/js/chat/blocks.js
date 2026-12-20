// Rich output blocks inside chat answers (tables, charts, dashboards).
//
// The runtime sends a 'block' event {block_id, kind, html_url}. The fragment
// at html_url is rendered by the server from stored tool results (the model
// never types the numbers), fetched here and copied into the message through
// the allow-list in sanitize.js. Chart containers in a fragment look like:
//
//   <div class="chat-chart" data-chat-chart
//        data-data-url="/api/chat/blocks/<id>/data?chart=0"
//        data-symbol="RELIANCE" data-exchange="NSE" data-timeframe="D"
//        data-title="RELIANCE D"></div>
//
// and are mounted with mountReadOnlyChart from the workspace's readonly.js,
// using the JSON at data-data-url ({bars, annotations?, indicators?,
// timeframe?, symbol?, exchange?}). Each chart gets an "Open in workspace"
// button (unless the fragment already has one) that raises
// "copilot:open-in-workspace" with {symbol, exchange, timeframe}; the
// workspace page module loads it into the main chart.
//
// The chart code is imported lazily, so a chat with no chart blocks never
// loads it, and so the pure helpers here run under node in the unit tests.
//
// Every load takes an AbortSignal from the chat log: clearing the log (a
// session switch, New chat) aborts the fetches in flight, and after every
// await a block or chart whose container left the page (or whose signal was
// aborted) is not mounted, or is destroyed at once if the mount had already
// started. Otherwise a chart finishing after the log was cleared would mount
// into a detached element and, through its theme observer, live and re-plot
// for the rest of the page's life.

import { BLOCK_POLICY, setSanitizedHtml } from "./sanitize.js";

/** Block fragments and their chart data come only from this prefix. */
export const BLOCK_PREFIX = "/api/chat/blocks/";
export const BLOCK_KINDS = ["table", "chart", "dashboard"];

const SYMBOL_RE = /^[A-Za-z0-9&._-]{1,64}$/;
const EXCHANGE_RE = /^[A-Z_]{2,16}$/;
const TIMEFRAME_RE = /^[0-9]{0,4}[A-Za-z]{1,8}$/;

/**
 * True for a same-origin block URL ("/api/chat/blocks/<id>" plus an optional
 * path and query), never another origin, scheme or a path that climbs out.
 * @param {unknown} url
 */
export function isBlockUrl(url) {
  if (typeof url !== "string" || !url.startsWith(BLOCK_PREFIX)) return false;
  if (url.includes("..") || url.includes("\\") || /\s/.test(url)) return false;
  return /^\/api\/chat\/blocks\/[A-Za-z0-9_-]{1,80}(\/[A-Za-z0-9_-]{1,40})?(\?[A-Za-z0-9_=&%.-]*)?$/.test(url);
}

/**
 * Validated {symbol, exchange, timeframe} from a dataset (or null): these go
 * into the main chart, so junk is refused rather than loaded.
 * @param {Record<string, string | undefined>} data
 */
export function openInWorkspaceDetail(data) {
  if (!data) return null;
  const symbol = String(data.symbol || "").trim().toUpperCase();
  const exchange = String(data.exchange || "").trim().toUpperCase();
  const timeframe = String(data.timeframe || "").trim();
  if (!SYMBOL_RE.test(symbol) || !EXCHANGE_RE.test(exchange)) return null;
  return { symbol, exchange, timeframe: TIMEFRAME_RE.test(timeframe) ? timeframe : "" };
}

/**
 * What a chart container asks for.
 * @param {{dataset: Record<string, string | undefined>}} el
 */
export function chartSpec(el) {
  const ds = el.dataset || {};
  const dataUrl = ds.dataUrl || ds.chartDataUrl || "";
  return {
    dataUrl: isBlockUrl(dataUrl) ? dataUrl : null,
    title: ds.title || "",
    instrument: openInWorkspaceDetail(ds),
  };
}

/**
 * The read-only mount's input from the block data JSON (tolerates a nested
 * {chart: {...}} body), with the container's instrument as a fallback.
 * @param {any} body
 * @param {ReturnType<typeof chartSpec>} spec
 */
export function chartData(body, spec) {
  const data = body && typeof body === "object" && body.chart && typeof body.chart === "object" ? body.chart : body;
  if (!data || typeof data !== "object" || !Array.isArray(data.bars)) return null;
  return {
    bars: data.bars,
    annotations: Array.isArray(data.annotations) ? data.annotations : [],
    indicators: Array.isArray(data.indicators) ? data.indicators : [],
    timeframe: data.timeframe || spec.instrument?.timeframe || undefined,
    symbol: data.symbol || spec.instrument?.symbol || undefined,
    exchange: data.exchange || spec.instrument?.exchange || undefined,
  };
}

async function defaultMount(el, data) {
  const { mountReadOnlyChart } = await import("../workspace/readonly.js");
  return mountReadOnlyChart(el, data);
}

async function defaultFetchJSON(url, signal) {
  const response = await fetch(url, {
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}`.trim());
  return response.json();
}

/** Mounted chart handles per container, destroyed when the chat is cleared. */
const HANDLES = new WeakMap();

/**
 * True when a load for `el` should stop: its signal was aborted or the
 * element is no longer in the page (an element without isConnected, as in
 * the node tests, counts as connected).
 * @param {any} el
 * @param {AbortSignal | undefined} signal
 */
export function isStale(el, signal) {
  return Boolean((signal && signal.aborted) || (el && el.isConnected === false));
}

function destroyHandle(handle) {
  if (handle && typeof handle.destroy === "function") {
    try {
      handle.destroy();
    } catch {
      // Already torn down.
    }
  }
}

/**
 * Mount every chart container under `root`. Each failure is shown on its own
 * container; the others still mount.
 * @param {{querySelectorAll: (sel: string) => ArrayLike<any>}} root
 * @param {{fetchJSON?: (url: string, signal?: AbortSignal) => Promise<any>, mount?: (el: any, data: any) => any, doc?: Document, signal?: AbortSignal}} [deps]
 * @returns {Promise<{mounted: number, failed: number, skipped: number}>}
 */
export async function mountChartsIn(root, deps = {}) {
  const fetchJSON = deps.fetchJSON || defaultFetchJSON;
  const mount = deps.mount || defaultMount;
  const doc = deps.doc || (typeof document !== "undefined" ? document : null);
  const signal = deps.signal;
  const targets = Array.from(root.querySelectorAll("[data-chat-chart]"));
  let mounted = 0;
  let failed = 0;
  let skipped = 0;
  await Promise.all(
    targets.map(async (el) => {
      if (el.dataset.mounted === "true") return;
      const spec = chartSpec(el);
      const canvas = chartCanvas(el, doc);
      if (doc && spec.instrument) addOpenButton(el, spec.instrument, doc);
      try {
        if (!spec.dataUrl) throw new Error("chart block has no data URL");
        const body = await fetchJSON(spec.dataUrl, signal);
        if (isStale(el, signal)) {
          skipped++;
          return;
        }
        const data = chartData(body, spec);
        if (!data) throw new Error("chart data is not in the expected shape");
        if (!data.bars.length) throw new Error("no bars for this chart");
        const handle = await mount(canvas, data);
        if (isStale(el, signal)) {
          // The log was cleared while the chart code loaded: never keep it.
          destroyHandle(handle);
          skipped++;
          return;
        }
        HANDLES.set(el, handle);
        el.dataset.mounted = "true";
        mounted++;
      } catch (err) {
        if (isStale(el, signal) || (err && err.name === "AbortError")) {
          skipped++;
          return;
        }
        failed++;
        el.dataset.mounted = "error";
        if (doc) showChartError(el, err, doc);
      }
    }),
  );
  return { mounted, failed, skipped };
}

/**
 * The element the chart fills: the fragment's [data-chart-canvas] child, or
 * one made here, so the chart never covers the container's other children.
 * @param {any} el
 * @param {Document | null} doc
 */
function chartCanvas(el, doc) {
  const existing = el.querySelector ? el.querySelector("[data-chart-canvas]") : null;
  if (existing) return existing;
  if (!doc) return el;
  const canvas = doc.createElement("div");
  canvas.className = "chat-chart-canvas";
  canvas.setAttribute("data-chart-canvas", "");
  el.append(canvas);
  return canvas;
}

/**
 * The "Open in workspace" action for a chart container (once).
 * @param {any} el
 * @param {{symbol: string, exchange: string, timeframe: string}} instrument
 * @param {Document} doc
 */
function addOpenButton(el, instrument, doc) {
  // The server's chart block already puts the button in the figure caption,
  // next to the container rather than inside it: look in the whole figure so
  // a chart never shows the action twice.
  const scope = (typeof el.closest === "function" && el.closest("figure")) || el;
  if (scope.querySelector("[data-open-in-workspace]")) return;
  const bar = doc.createElement("div");
  bar.className = "chat-chart-actions";
  const button = doc.createElement("button");
  button.type = "button";
  button.className = "btn-secondary btn-sm";
  button.setAttribute("data-open-in-workspace", "");
  button.dataset.symbol = instrument.symbol;
  button.dataset.exchange = instrument.exchange;
  button.dataset.timeframe = instrument.timeframe;
  const tf = instrument.timeframe ? ` ${instrument.timeframe}` : "";
  button.textContent = "Open in workspace";
  button.setAttribute("aria-label", `Open ${instrument.symbol} ${instrument.exchange}${tf} in the workspace chart`);
  bar.append(button);
  el.append(bar);
}

function showChartError(el, err, doc) {
  const box = doc.createElement("p");
  box.className = "chat-block-error";
  box.setAttribute("role", "status");
  box.textContent = `Chart unavailable: ${String((err && err.message) || err).slice(0, 200)}`;
  el.append(box);
}

/** Destroy the charts mounted under `root` (session switch, panel reset). */
export function destroyChartsIn(root) {
  for (const el of Array.from(root.querySelectorAll("[data-chat-chart]"))) {
    destroyHandle(HANDLES.get(el));
    HANDLES.delete(el);
  }
}

/**
 * Fetch a block fragment and put it into `container` (browser only).
 * @param {HTMLElement} container the block's wrapper in the message
 * @param {{block_id?: string, kind?: string, html_url?: string}} block
 * @param {{signal?: AbortSignal}} [options] aborted when the chat log is cleared
 * @returns {Promise<boolean>} true when the fragment was shown
 */
export async function loadBlock(container, block, options = {}) {
  const signal = options.signal;
  const doc = container.ownerDocument;
  const kind = BLOCK_KINDS.includes(String(block.kind)) ? String(block.kind) : "table";
  container.className = `chat-block chat-block-${kind}`;
  container.dataset.blockId = String(block.block_id || "");
  container.dataset.kind = kind;
  container.setAttribute("aria-busy", "true");
  const loading = doc.createElement("p");
  loading.className = "chat-block-loading";
  loading.textContent = kind === "table" ? "Loading table..." : kind === "chart" ? "Loading chart..." : "Loading dashboard...";
  container.replaceChildren(loading);
  try {
    if (!isBlockUrl(block.html_url)) throw new Error("block URL refused");
    const response = await fetch(block.html_url, {
      credentials: "same-origin",
      headers: { Accept: "text/html" },
      cache: "no-store",
      signal,
    });
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`.trim());
    const html = await response.text();
    if (isStale(container, signal)) return false;
    const body = doc.createElement("div");
    body.className = "chat-block-body";
    setSanitizedHtml(body, html, BLOCK_POLICY);
    container.replaceChildren(body);
    container.removeAttribute("aria-busy");
    await mountChartsIn(body, { doc, signal });
    return !isStale(container, signal);
  } catch (err) {
    container.removeAttribute("aria-busy");
    if (isStale(container, signal) || (err && err.name === "AbortError")) return false;
    const box = doc.createElement("div");
    box.className = "chat-block-error";
    box.setAttribute("role", "status");
    const text = doc.createElement("span");
    text.textContent = `This ${kind} could not be loaded: ${String((err && err.message) || err).slice(0, 200)}`;
    const retry = doc.createElement("button");
    retry.type = "button";
    retry.className = "btn-ghost btn-sm";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => void loadBlock(container, block, options));
    box.append(text, retry);
    container.replaceChildren(box);
    return false;
  }
}
