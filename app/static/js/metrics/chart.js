// Trend charts of the Learning dashboard: pure shaping plus a small SVG renderer.
//
// A chart spec comes from the server (app/services/metrics/dashboard.py):
//   {id, title, unit, x_kind: "date" | "category", x: [key], series: [{key, label, values}], empty}
// with one value per x key; null is a gap (no data in that period), never 0.
//
// buildChartModel() turns a spec into screen geometry (pure, unit tested
// under node); renderChart() draws that model as SVG with createElementNS
// and textContent only, so no server or user text is parsed as markup, and
// colours come from classes (the CSP forbids inline styles).
//
// Design rules (one y axis per chart, fixed colour order by series, a
// legend for two or more series, 2px lines with markers, a native tooltip
// per point) follow the app's chart conventions.

/** Categorical colours in fixed order (validated for colour vision deficiency). */
export const SERIES_CLASSES = [
  { stroke: "stroke-[#257de0] dark:stroke-[#338ced]", fill: "fill-[#257de0] dark:fill-[#338ced]", swatch: "bg-[#257de0] dark:bg-[#338ced]" },
  { stroke: "stroke-[#f47230] dark:stroke-[#e76624]", fill: "fill-[#f47230] dark:fill-[#e76624]", swatch: "bg-[#f47230] dark:bg-[#e76624]" },
  { stroke: "stroke-[#00b894] dark:stroke-[#00a888]", fill: "fill-[#00b894] dark:fill-[#00a888]", swatch: "bg-[#00b894] dark:bg-[#00a888]" },
  { stroke: "stroke-[#f2a600] dark:stroke-[#d28e05]", fill: "fill-[#f2a600] dark:fill-[#d28e05]", swatch: "bg-[#f2a600] dark:bg-[#d28e05]" },
  { stroke: "stroke-[#ee7fac] dark:stroke-[#e24d8b]", fill: "fill-[#ee7fac] dark:fill-[#e24d8b]", swatch: "bg-[#ee7fac] dark:bg-[#e24d8b]" },
  { stroke: "stroke-[#008a17] dark:stroke-[#0aac23]", fill: "fill-[#008a17] dark:fill-[#0aac23]", swatch: "bg-[#008a17] dark:bg-[#0aac23]" },
];

export const UNITS = ["percent", "count", "decimal", "atr", "bars", "ms", "tokens"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?$/;
const SVG_NS = "http://www.w3.org/2000/svg";

/** @param {unknown} v */
export function isNumber(v) {
  return typeof v === "number" && Number.isFinite(v);
}

/**
 * The text of a value in a unit, as the server templates print it.
 * @param {unknown} value
 * @param {string} unit
 */
export function formatValue(value, unit) {
  if (!isNumber(value)) return "No data";
  switch (unit) {
    case "percent":
      return `${(value * 100).toFixed(1)}%`;
    case "atr":
      return `${value.toFixed(2)} ATR`;
    case "bars":
      return `${value.toFixed(1)} bars`;
    case "count":
      return String(Math.round(value));
    case "ms":
      return `${Math.round(value)} ms`;
    case "tokens":
      return String(Math.round(value));
    default:
      return value.toFixed(2);
  }
}

/**
 * A short axis label: "2026-12-07" becomes "7 Dec", an hour bucket
 * "2026-12-07T14:00" becomes "7 Dec 14:00"; category keys stay as they are.
 * @param {string} key
 * @param {string} xKind
 */
export function xLabel(key, xKind) {
  if (xKind !== "date") return String(key);
  const m = DATE_RE.exec(String(key));
  if (!m) return String(key);
  const month = MONTHS[Number(m[2]) - 1];
  if (!month) return String(key);
  const day = `${Number(m[3])} ${month}`;
  return m[4] ? `${day} ${m[4]}:${m[5]}` : day;
}

/**
 * Evenly spaced indices for at most `max` x labels, always including the first and last.
 * @param {number} n
 * @param {number} [max]
 */
export function tickIndices(n, max = 6) {
  if (n <= 0) return [];
  if (n <= max) return Array.from({ length: n }, (_, i) => i);
  const step = (n - 1) / (max - 1);
  const out = new Set();
  for (let i = 0; i < max; i++) out.add(Math.round(i * step));
  return [...out].sort((a, b) => a - b);
}

/**
 * A "nice" step (1, 2 or 5 times a power of ten) for about `count` intervals.
 * @param {number} span
 * @param {number} count
 */
export function niceStep(span, count) {
  if (!(span > 0)) return 1;
  const raw = span / Math.max(1, count);
  const power = 10 ** Math.floor(Math.log10(raw));
  const unit = raw / power;
  const nice = unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 5 ? 5 : 10;
  return nice * power;
}

/**
 * The y range and ticks. Rates always span 0 to 100%; other units start at 0
 * and end at a nice step above the largest value (counts use whole steps).
 * @param {Array<{values: unknown[]}>} series
 * @param {string} unit
 */
export function yScale(series, unit) {
  if (unit === "percent") return { min: 0, max: 1, ticks: [0, 0.25, 0.5, 0.75, 1] };
  let top = 0;
  for (const s of series) for (const v of s.values || []) if (isNumber(v) && v > top) top = v;
  if (top <= 0) top = 1;
  let step = niceStep(top, 4);
  if (unit === "count" || unit === "bars") step = Math.max(1, Math.ceil(step));
  const max = Math.ceil(top / step) * step;
  const ticks = [];
  for (let t = 0; t <= max + step / 1e6; t += step) ticks.push(Number(t.toFixed(10)));
  return { min: 0, max, ticks };
}

/**
 * Split values into runs of consecutive known points (a null breaks the line).
 * @param {unknown[]} values
 * @returns {number[][]} index runs
 */
export function segments(values) {
  const runs = [];
  let current = [];
  values.forEach((v, i) => {
    if (isNumber(v)) {
      current.push(i);
    } else if (current.length) {
      runs.push(current);
      current = [];
    }
  });
  if (current.length) runs.push(current);
  return runs;
}

/**
 * Validate a server spec; returns null for anything malformed.
 * @param {any} spec
 */
export function normaliseSpec(spec) {
  if (!spec || typeof spec !== "object" || !Array.isArray(spec.x) || !Array.isArray(spec.series)) return null;
  const n = spec.x.length;
  const series = spec.series
    .filter((s) => s && typeof s === "object" && Array.isArray(s.values))
    .map((s) => ({
      key: String(s.key ?? ""),
      label: String(s.label ?? ""),
      values: Array.from({ length: n }, (_, i) => (isNumber(s.values[i]) ? s.values[i] : null)),
    }));
  return {
    id: String(spec.id ?? ""),
    title: String(spec.title ?? ""),
    unit: UNITS.includes(spec.unit) ? spec.unit : "decimal",
    xKind: spec.x_kind === "category" ? "category" : "date",
    x: spec.x.map((k) => String(k)),
    series,
  };
}

/**
 * Screen geometry of a chart. Pure.
 * @param {any} spec server chart spec
 * @param {{width?: number, height?: number}} [size]
 */
export function buildChartModel(spec, size = {}) {
  const s = normaliseSpec(spec);
  if (!s) return null;
  const width = Math.max(240, Math.round(size.width || 600));
  const height = Math.max(120, Math.round(size.height || 192));
  const pad = { left: 52, right: 12, top: 10, bottom: 24 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const n = s.x.length;
  const y = yScale(s.series, s.unit);
  const xAt = (i) => pad.left + (n <= 1 ? plotW / 2 : (i * plotW) / (n - 1));
  const yAt = (v) => pad.top + plotH - ((v - y.min) / (y.max - y.min || 1)) * plotH;
  const round = (v) => Math.round(v * 10) / 10;

  const series = s.series.map((item, index) => {
    const points = [];
    item.values.forEach((v, i) => {
      if (isNumber(v)) {
        points.push({
          x: round(xAt(i)),
          y: round(yAt(Math.min(Math.max(v, y.min), y.max))),
          value: v,
          text: `${item.label}, ${xLabel(s.x[i], s.xKind)}: ${formatValue(v, s.unit)}`,
        });
      }
    });
    const paths = segments(item.values)
      .filter((run) => run.length > 1)
      .map((run) => run.map((i, j) => `${j ? "L" : "M"}${round(xAt(i))} ${round(yAt(item.values[i]))}`).join(" "));
    return { key: item.key, label: item.label, colour: SERIES_CLASSES[index % SERIES_CLASSES.length], paths, points };
  });

  return {
    width,
    height,
    unit: s.unit,
    plot: { left: pad.left, top: pad.top, right: width - pad.right, bottom: pad.top + plotH },
    xTicks: tickIndices(n).map((i) => ({ x: round(xAt(i)), label: xLabel(s.x[i], s.xKind) })),
    yTicks: y.ticks.map((t) => ({ y: round(yAt(t)), label: yTickLabel(t, s.unit) })),
    series,
    legend: series.length > 1 ? series.map((item) => ({ label: item.label, swatch: item.colour.swatch })) : [],
  };
}

/**
 * A y axis tick label: whole percents for rates, no unit suffix (the chart says it).
 * @param {number} value
 * @param {string} unit
 */
export function yTickLabel(value, unit) {
  if (!isNumber(value)) return "";
  if (unit === "percent") return `${Math.round(value * 100)}%`;
  if (unit === "count" || unit === "bars" || unit === "ms" || unit === "tokens") return String(Math.round(value));
  return String(Number(value.toFixed(2)));
}

function el(doc, name, attrs = {}, cls = "") {
  const node = doc.createElementNS(SVG_NS, name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  if (cls) node.setAttribute("class", cls);
  return node;
}

/**
 * Draw a chart model into `canvas` (replacing its content) and its legend into `legend`.
 * @param {Element} canvas
 * @param {ReturnType<typeof buildChartModel>} model
 * @param {{doc?: Document, legend?: Element | null}} [opts]
 */
export function renderChart(canvas, model, opts = {}) {
  const doc = opts.doc || canvas.ownerDocument;
  canvas.replaceChildren();
  if (!model) return null;
  const svg = el(doc, "svg", { viewBox: `0 0 ${model.width} ${model.height}`, width: "100%", height: "100%", focusable: "false" }, "block overflow-visible");
  svg.setAttribute("aria-hidden", "true");
  const axisText = "fill-slate-500 dark:fill-slate-400 text-[10px]";
  const grid = "stroke-slate-200 dark:stroke-slate-700";
  for (const t of model.yTicks) {
    svg.append(el(doc, "line", { x1: model.plot.left, x2: model.plot.right, y1: t.y, y2: t.y, "stroke-width": 1 }, grid));
    const label = el(doc, "text", { x: model.plot.left - 6, y: t.y + 3, "text-anchor": "end" }, axisText);
    label.textContent = t.label;
    svg.append(label);
  }
  for (const t of model.xTicks) {
    const label = el(doc, "text", { x: t.x, y: model.height - 6, "text-anchor": "middle" }, axisText);
    label.textContent = t.label;
    svg.append(label);
  }
  for (const s of model.series) {
    for (const d of s.paths) {
      svg.append(el(doc, "path", { d, fill: "none", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, s.colour.stroke));
    }
    for (const p of s.points) {
      const dot = el(doc, "circle", { cx: p.x, cy: p.y, r: 4, "stroke-width": 2 }, `${s.colour.fill} stroke-white dark:stroke-slate-900`);
      const title = el(doc, "title");
      title.textContent = p.text;
      dot.append(title);
      svg.append(dot);
    }
  }
  canvas.append(svg);
  const legend = opts.legend;
  if (legend) {
    legend.replaceChildren();
    for (const item of model.legend) {
      const li = doc.createElement("li");
      li.className = "flex items-center gap-1";
      const swatch = doc.createElement("span");
      swatch.className = `inline-block h-2 w-3 rounded-sm ${item.swatch}`;
      const text = doc.createElement("span");
      text.className = "muted";
      text.textContent = item.label;
      li.append(swatch, text);
      legend.append(li);
    }
  }
  return svg;
}
