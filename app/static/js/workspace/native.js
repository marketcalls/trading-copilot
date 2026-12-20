// Pure helpers between normalized annotations and openalgo-charts drawings.
// No DOM and no chart import, so they run under `node --test` as well as in
// the browser (tests/js/native.test.mjs).
//
// One mapping only: the server's adapter (app/services/chart/adapter.py)
// builds every drawing, colours and labels included, and sends it with each
// annotation as `native` / `companions`, for both themes in
// `native_themes`. The browser renders those drawings as they are and only
// narrows `policy.editable` (a drag is offered on the annotation's own
// timeframe only, never while a correction is being saved). Geometry always
// comes from the server's points, which stay the source of truth.

/** Our tool names to the library's tool ids (see docs/phase0-research.md b1). */
export const TOOL_MAP = Object.freeze({
  zone: "rectangle",
  trendline: "trend-line",
  ray: "ray",
  hline: "horizontal-line",
  vline: "vertical-line",
  text: "text",
  swing: "copilot-swing",
});

export const LABEL_SUFFIX = ":label";

export const SWING_LABELS = Object.freeze(["HH", "HL", "LH", "LL", "SH", "SL"]);
/** Swing labels drawn above the bar (highs); the rest are drawn below (lows). */
export const SWING_HIGHS = Object.freeze(new Set(["HH", "LH", "SH"]));

const MAX_LABEL = 80;

/**
 * The swing kind a copilot-swing drawing shows: `props.swing` as the server
 * sets it (the canonical semantic), else "SH". Shared with swing-tool.js so
 * the registered tool and the tests read it the same way.
 * @param {any} drawing
 */
export function swingOf(drawing) {
  const props = (drawing && drawing.props) || {};
  const value = typeof props.swing === "string" ? props.swing.toUpperCase() : "";
  return SWING_LABELS.includes(value) ? value : "SH";
}

/**
 * Plain, bounded text for chart labels and HTML text nodes. Canvas text is
 * never parsed as markup, but control characters and runaway length from an
 * agent would still break the layout, so they are removed here.
 * @param {unknown} value
 * @param {number} [max]
 */
export function cleanText(value, max = MAX_LABEL) {
  if (value === null || value === undefined) return "";
  // eslint-disable-next-line no-control-regex
  const text = String(value).replace(/[\u0000-\u001f\u007f-\u009f]+/g, " ").replace(/\s+/g, " ").trim();
  return text.length > max ? `${text.slice(0, max - 1)}...` : text;
}

/** @param {{status?: string, author?: string}} annotation */
export function isAgentProposal(annotation) {
  return annotation.author === "agent" && annotation.status === "proposed";
}

/** Soft-deleted on the server (the normalized shape sends `deleted: true`). */
export function isDeleted(annotation) {
  return Boolean(annotation && (annotation.deleted === true || annotation.deleted_at));
}

/** Text added to the chart label of a drawing whose prices came from an image. */
export const ESTIMATED_IMAGE_TEXT = "estimated from image";

/**
 * True while an annotation shows prices that are estimates read from an
 * attached image. Decided per point: some point still has price_source
 * "estimated_image". An anchor the user dragged or a chat revision moved
 * becomes "human", and the agent's confirm_annotation_prices tool (the
 * server checks the price against the bars) turns an estimate into
 * "snapped"; an edited zone whose other edge was never moved or confirmed
 * keeps the label. Accepting the drawing ends the label too, by decision:
 * the user vouched for it, although the stored provenance stays
 * "estimated_image" so lessons can tell confirmed prices from estimates.
 * @param {{points?: {price_source?: string}[], status?: string} | null | undefined} annotation
 */
export function isEstimatedFromImage(annotation) {
  if (!annotation || annotation.status === "accepted") return false;
  const points = Array.isArray(annotation.points) ? annotation.points : [];
  return points.some((p) => p && p.price_source === "estimated_image");
}

function markEstimated(drawing) {
  if (!drawing.text || typeof drawing.text.value !== "string") return;
  if (drawing.text.value.includes(ESTIMATED_IMAGE_TEXT)) return;
  drawing.text = { ...drawing.text, value: `${drawing.text.value} (${ESTIMATED_IMAGE_TEXT})` };
}

/**
 * Whether an annotation belongs on a chart of timeframe `tf`. `visible_on`
 * null means every timeframe.
 * @param {{visible_on?: string[] | null}} annotation
 * @param {string} tf
 */
export function isVisibleOn(annotation, tf) {
  const list = annotation.visible_on;
  if (list === null || list === undefined) return true;
  return Array.isArray(list) && list.includes(tf);
}

/** @param {unknown} drawing */
export function copilotMeta(drawing) {
  const props = drawing && typeof drawing === "object" ? /** @type {any} */ (drawing).props : null;
  const meta = props && typeof props === "object" ? props.copilot : null;
  return meta && typeof meta === "object" && typeof meta.annotation_id === "string" ? meta : null;
}

/** @param {string} id */
export function isLabelId(id) {
  return typeof id === "string" && id.endsWith(LABEL_SUFFIX);
}

function finitePrice(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** The server's drawings for one theme: {native, companions}, or null. */
export function serverDrawings(annotation, theme) {
  const themes = annotation && annotation.native_themes;
  const chosen = themes && typeof themes === "object" ? themes[theme === "dark" ? "dark" : "light"] : null;
  if (chosen && chosen.native && typeof chosen.native === "object") return chosen;
  if (annotation && annotation.native && typeof annotation.native === "object") {
    return { native: annotation.native, companions: annotation.companions || [] };
  }
  return null;
}

/**
 * Native drawings for one annotation, exactly as the server built them: the
 * drawing whose id equals the annotation id, plus its read-only companion
 * label for line tools. The browser changes four things only:
 * - `policy.editable` is narrowed by `options.editable`;
 * - `visible` is true (whether an annotation is shown at all, rejected ones
 *   included, is decided by the layer before it gets here);
 * - an anchor without a price of its own (a vertical line from hand-built
 *   input) borrows `fallbackPrice`, never sent back to the server;
 * - while its prices are estimates from an image (isEstimatedFromImage), the
 *   label text says so, so the chart never shows them as data.
 *
 * @param {any} annotation normalized annotation with `native_themes`
 * @param {{theme: "light" | "dark", editable: boolean, fallbackPrice?: (time: number) => number | null}} options
 * @returns {any[]}
 */
export function annotationToNative(annotation, options) {
  if (!annotation || !TOOL_MAP[annotation.tool]) return [];
  const set = serverDrawings(annotation, options.theme);
  if (!set) return [];
  const fallback = options.fallbackPrice || (() => null);
  const main = structuredClone(set.native);
  if (main.id !== annotation.id || !Array.isArray(main.points) || !main.points.length) return [];
  const source = Array.isArray(annotation.points) ? annotation.points : [];
  main.points = main.points.map((p, i) => {
    const time = Number(p.time);
    const own = source[i] ? finitePrice(source[i].price) : null;
    return { time, price: own ?? fallback(time) ?? finitePrice(Number(p.price)) ?? 0 };
  });
  const serverEditable = !(main.policy && main.policy.editable === false);
  main.policy = { ...(main.policy || {}), editable: Boolean(options.editable && serverEditable), selectable: true };
  main.visible = true;
  const estimated = isEstimatedFromImage(annotation);
  if (estimated) markEstimated(main);
  const out = [main];
  for (const companion of Array.isArray(set.companions) ? set.companions : []) {
    if (!companion || companion.id !== `${annotation.id}${LABEL_SUFFIX}`) continue;
    const label = structuredClone(companion);
    label.points = (label.points || []).map((p) => {
      const anchor = main.points.find((q) => q.time === Number(p.time));
      return { time: Number(p.time), price: anchor ? anchor.price : finitePrice(Number(p.price)) ?? 0 };
    });
    label.policy = { selectable: false, editable: false, listed: false };
    label.visible = true;
    if (estimated) markEstimated(label);
    out.push(label);
  }
  return out;
}

/**
 * Nearest time in an ascending list of bar times.
 * @param {number[]} times
 * @param {number} t
 */
export function snapTime(times, t) {
  if (!times.length) return Math.round(t);
  let lo = 0;
  let hi = times.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (times[mid] < t) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(times[lo - 1] - t) <= Math.abs(times[lo] - t)) return times[lo - 1];
  return times[lo];
}

/**
 * Whether a dragged anchor moved from where it was last rendered. The time
 * counts as unchanged when it is the same bar (inside the loaded bars) or
 * exactly the same number (outside them); the price when it moved less than
 * half a tick (or only by pixel round-trip noise). A vertical line has no
 * price of its own.
 *
 * @param {{time: number, price: number}} dragged
 * @param {{time: number, price: number}} rendered
 * @param {{times?: number[], tickSize?: number | null, vline?: boolean}} [options]
 */
export function anchorMoved(dragged, rendered, options = {}) {
  const times = options.times || [];
  const t = Number(dragged.time);
  const t0 = Number(rendered.time);
  let sameTime = t === t0;
  if (!sameTime && times.length) {
    const first = times[0];
    const last = times[times.length - 1];
    const inside = (x) => x >= first && x <= last;
    sameTime = inside(t) && inside(t0) && snapTime(times, t) === snapTime(times, t0);
  }
  if (!sameTime) return true;
  if (options.vline) return false;
  const price = Number(dragged.price);
  const price0 = Number(rendered.price);
  if (!Number.isFinite(price) || !Number.isFinite(price0)) return price !== price0;
  const scale = Math.max(Math.abs(price), Math.abs(price0), 1);
  const tick = options.tickSize && options.tickSize > 0 ? options.tickSize : 0;
  return Math.abs(price - price0) > Math.max(tick / 2, scale * 1e-9);
}

/**
 * Points for POST /edit from a dragged drawing.
 *
 * Only the anchors the human actually moved change. An anchor that did not
 * move (compared with `rendered`, the drawing as last rendered) is sent back
 * exactly as the server stored it, so an anchor older than the loaded bars
 * is never pulled onto the oldest loaded bar. A moved anchor is sent with
 * its raw time and price: the server snaps it to a real bar of the
 * annotation's own timeframe and the price to the tick (and refuses an
 * anchor beyond the newest bar instead of clamping it). A vertical line
 * sends no price. Only time and price are sent: never `space` or
 * `viewportPoints`.
 *
 * @param {{tool: string, points: {time: number, price: number | null}[]}} annotation
 * @param {{points: {time: number, price: number}[]}} drawing
 * @param {{time: number, price: number}[] | null | undefined} rendered
 * @param {{times?: number[], tickSize?: number | null}} [options]
 */
export function editPoints(annotation, drawing, rendered, options = {}) {
  const vline = annotation.tool === "vline";
  const stored = Array.isArray(annotation.points) ? annotation.points : [];
  return drawing.points.map((p, i) => {
    const before = rendered && rendered[i];
    const original = stored[i];
    if (before && original && !anchorMoved(p, before, { ...options, vline })) {
      return { time: Number(original.time), price: vline ? null : finitePrice(original.price) };
    }
    return {
      time: Math.round(Number(p.time)),
      price: vline ? null : finitePrice(Number(p.price)),
    };
  });
}

/** Server points reduced to what a drag can change, for comparison. */
export function comparablePoints(annotation, points) {
  return points.map((p) => ({
    time: Number(p.time),
    price: annotation.tool === "vline" ? null : finitePrice(p.price),
  }));
}

/**
 * True when two point lists are the same geometry. Prices compare with a
 * relative tolerance because a drag round-trips through pixel coordinates.
 */
export function samePoints(a, b) {
  if (a.length !== b.length) return false;
  return a.every((p, i) => {
    const q = b[i];
    if (p.time !== q.time) return false;
    if (p.price === null || q.price === null) return p.price === q.price;
    const scale = Math.max(Math.abs(p.price), Math.abs(q.price), 1);
    return Math.abs(p.price - q.price) <= scale * 1e-9;
  });
}

/** Body of POST /api/chart/annotations/{id}/edit. */
export function buildEditPayload(annotation, points) {
  return { version: annotation.version, points };
}

/** Body of POST /accept or /reject. */
export function buildDecisionPayload(annotation, reason) {
  const body = { version: annotation.version };
  const text = cleanText(reason, 500);
  if (text) body.reason = text;
  return body;
}

/**
 * The nearest-bar hint of a refused edit, as text. The server sends
 * `hints.nearest_bar_times: [{time, label}]` (labels in IST) when an anchor
 * time is not a bar of the annotation's timeframe.
 */
export function hintText(body) {
  const hints = body && typeof body === "object" ? body.hints : null;
  if (!hints || typeof hints !== "object") return "";
  const times = Array.isArray(hints.nearest_bar_times) ? hints.nearest_bar_times : [];
  const labels = times
    .map((t) => (t && typeof t === "object" ? cleanText(t.label || t.time, 40) : cleanText(t, 40)))
    .filter(Boolean)
    .slice(0, 4);
  return labels.length ? ` Nearest bars: ${labels.join(", ")}.` : "";
}
