// Pure helpers that map normalized annotations to openalgo-charts drawings and
// back. No DOM and no chart import, so they run under `node --test` as well as
// in the browser (tests/js/native.test.mjs).
//
// The server stores annotations in its own normalized shape (tool, semantic,
// author, status, points with price_source). The chart wants native drawing
// JSON. Styling is decided here, on the client, because it depends on the
// light or dark theme the browser is showing; geometry always comes from the
// server's points, which stay the source of truth.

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

/** Line tools render no text of their own, so a label is a companion drawing. */
export const LABELLED_LINE_TOOLS = Object.freeze(new Set(["trendline", "ray", "hline", "vline"]));

export const LABEL_SUFFIX = ":label";

export const SWING_LABELS = Object.freeze(["HH", "HL", "LH", "LL", "SH", "SL"]);
/** Swing labels drawn above the bar (highs); the rest are drawn below (lows). */
export const SWING_HIGHS = Object.freeze(new Set(["HH", "LH", "SH"]));

const MAX_LABEL = 80;
const MAX_NOTE = 280;

// Semantic palette. Explicit colours always: an unset drawing colour falls back
// to the theme's line colour, which would make agent drawings look like the
// price line. Each family has a light-theme and a dark-theme shade.
const PALETTE = Object.freeze({
  supply: { light: "#dc2626", dark: "#f87171" },
  demand: { light: "#16a34a", dark: "#4ade80" },
  balance: { light: "#d97706", dark: "#fbbf24" },
  trend: { light: "#2563eb", dark: "#60a5fa" },
  level: { light: "#7c3aed", dark: "#a78bfa" },
  time: { light: "#0891b2", dark: "#22d3ee" },
  note: { light: "#475569", dark: "#cbd5e1" },
  rejected: { light: "#94a3b8", dark: "#64748b" },
});

// Free-text semantics are matched by keyword so a new label from the agent
// still lands in a sensible colour family instead of the default.
const SEMANTIC_FAMILIES = [
  ["supply", ["supply", "resistance", "swing_high", "high", "bear", "distribution"]],
  ["demand", ["demand", "support", "swing_low", "low", "bull", "accumulation"]],
  ["balance", ["balance", "consolidation", "range", "base", "value"]],
  ["trend", ["trend", "channel", "ray"]],
  ["time", ["time", "session", "event", "vline"]],
  ["note", ["note", "text", "comment"]],
];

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

/** @param {string | null | undefined} semantic */
export function semanticFamily(semantic) {
  const key = String(semantic || "").toLowerCase();
  if (key in PALETTE) return key;
  for (const [family, words] of SEMANTIC_FAMILIES) {
    if (words.some((word) => key.includes(word))) return family;
  }
  return "level";
}

/**
 * @param {string | null | undefined} semantic
 * @param {"light" | "dark"} theme
 * @param {string} [status]
 */
export function colorFor(semantic, theme, status) {
  const family = status === "rejected" ? "rejected" : semanticFamily(semantic);
  return PALETTE[family][theme === "dark" ? "dark" : "light"];
}

/**
 * `#rrggbb` plus an alpha as an rgba() string.
 * @param {string} hex
 * @param {number} alpha
 */
export function withAlpha(hex, alpha) {
  const match = /^#([0-9a-f]{6})$/i.exec(hex);
  if (!match) return hex;
  const n = Number.parseInt(match[1], 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

/** Status-dependent stroke. Proposals are dashed and translucent until accepted. */
export function statusStyle(status) {
  switch (status) {
    case "proposed":
      return { lineStyle: "dashed", alpha: 0.75, lineWidth: 1.5, fillOpacity: 0.07 };
    case "rejected":
      return { lineStyle: "dotted", alpha: 0.5, lineWidth: 1, fillOpacity: 0.04 };
    default:
      return { lineStyle: "solid", alpha: 1, lineWidth: 2, fillOpacity: 0.14 };
  }
}

/** @param {{status?: string, author?: string}} annotation */
export function isAgentProposal(annotation) {
  return annotation.author === "agent" && annotation.status === "proposed";
}

/** Label text shown on the chart, with the small AI tag on agent proposals. */
export function labelText(annotation) {
  const label = cleanText(annotation.label);
  if (isAgentProposal(annotation)) return label ? `AI  ${label}` : "AI";
  return label;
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

/**
 * Anchors as the chart wants them. A vertical line has no price of its own,
 * so it borrows `fallbackPrice` (the close of the bar under it) to give the
 * library a finite number; that price is never sent back to the server.
 */
function nativePoints(points, fallbackPrice) {
  return points.map((p) => ({
    time: Number(p.time),
    price: finitePrice(p.price) ?? fallbackPrice(Number(p.time)) ?? 0,
  }));
}

/**
 * Native drawings for one annotation: the drawing whose id equals the
 * annotation id, plus a read-only companion label for line tools.
 *
 * @param {any} annotation normalized annotation from the server
 * @param {{theme: "light" | "dark", editable: boolean, fallbackPrice?: (time: number) => number | null}} options
 * @returns {any[]}
 */
export function annotationToNative(annotation, options) {
  const tool = TOOL_MAP[annotation.tool];
  if (!tool || !Array.isArray(annotation.points) || annotation.points.length === 0) return [];
  const fallback = options.fallbackPrice || (() => null);
  const status = annotation.status || "proposed";
  const base = colorFor(annotation.semantic, options.theme, status);
  const look = statusStyle(status);
  const color = look.alpha < 1 ? withAlpha(base, look.alpha) : base;
  const points = nativePoints(annotation.points, fallback);
  const editable = options.editable && status !== "rejected";
  const copilot = {
    annotation_id: annotation.id,
    semantic: cleanText(annotation.semantic, 40),
    author: annotation.author,
    status,
    version: annotation.version,
    timeframe: annotation.timeframe,
  };
  const drawing = {
    id: annotation.id,
    tool,
    points,
    paneIndex: 0,
    style: { color, lineWidth: look.lineWidth, lineStyle: look.lineStyle },
    props: { copilot },
    // Read-only drawings still select (so Accept and Reject stay reachable)
    // but cannot be dragged. Agent drawings the human may correct must stay
    // editable. The policy is always explicit because a patch merges it flag
    // by flag: leaving it out would never lift an earlier `editable: false`.
    policy: { editable, selectable: true },
  };
  const label = labelText(annotation);
  switch (annotation.tool) {
    case "zone":
      drawing.style = {
        ...drawing.style,
        fill: true,
        fillColor: base,
        fillOpacity: look.fillOpacity,
      };
      if (label) {
        drawing.text = {
          value: label,
          color,
          fontSize: 11,
          bold: status !== "proposed",
          position: "inside",
          valign: "top",
          align: "left",
        };
      }
      break;
    case "ray":
      drawing.style = { ...drawing.style, extendRight: true };
      break;
    case "hline":
      drawing.style = { ...drawing.style, showLabels: true };
      break;
    case "text":
      drawing.text = {
        value: cleanText(annotation.note || annotation.label, MAX_NOTE) || label || "Note",
        color,
        fontSize: 12,
        background: true,
        backgroundColor: options.theme === "dark" ? "#0f172a" : "#ffffff",
        backgroundOpacity: 0.85,
        border: true,
        borderColor: color,
        wrap: true,
        wrapWidth: 240,
      };
      if (isAgentProposal(annotation)) drawing.text.value = `AI  ${drawing.text.value}`;
      break;
    case "swing": {
      const swing = SWING_LABELS.includes(String(annotation.label).toUpperCase())
        ? String(annotation.label).toUpperCase()
        : "SH";
      drawing.props = { copilot, swing, ai: isAgentProposal(annotation) };
      break;
    }
    default:
      break;
  }
  const out = [drawing];
  if (LABELLED_LINE_TOOLS.has(annotation.tool) && label) {
    out.push(companionLabel(annotation, points, label, color));
  }
  return out;
}

function companionLabel(annotation, points, label, color) {
  // Trend lines and rays are labelled at their far anchor, where the eye
  // follows the line to; levels at their only anchor.
  const anchor = points.length > 1 ? points[points.length - 1] : points[0];
  return {
    id: `${annotation.id}${LABEL_SUFFIX}`,
    tool: "text",
    points: [{ time: anchor.time, price: anchor.price }],
    paneIndex: 0,
    style: { color },
    text: { value: label, color, fontSize: 11 },
    props: { copilotLabel: annotation.id },
    // Never draggable and never selectable: a click passes through to the line.
    policy: { selectable: false, editable: false, listed: false },
  };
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
 * Points for POST /edit from a dragged drawing. Times are snapped to the
 * loaded bar times (the server rejects anything else); prices go as dragged
 * and the server snaps them to the tick size. A vertical line sends no price.
 * Only time and price are sent: never `space` or `viewportPoints`.
 *
 * @param {{tool: string}} annotation
 * @param {{points: {time: number, price: number}[]}} drawing
 * @param {number[]} barTimes
 */
export function editPoints(annotation, drawing, barTimes) {
  return drawing.points.map((p) => ({
    time: snapTime(barTimes, Number(p.time)),
    price: annotation.tool === "vline" ? null : finitePrice(Number(p.price)),
  }));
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
