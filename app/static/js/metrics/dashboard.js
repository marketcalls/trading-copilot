// Learning dashboard page module (templates/learning_dashboard.html).
//
// The page is complete without this script: tiles, tables and each chart's
// data table come from the server. Here the trend charts are drawn as SVG
// from the JSON API with the same filters (data-dashboard-url and
// data-models-url on #metrics-root, both same-origin /api/metrics/ paths),
// and the model comparison table gets sortable columns. Charts are redrawn
// when the window is resized so text never stretches.

import { buildChartModel, renderChart } from "./chart.js";
import { attachSort } from "./table.js";

const API_RE = /^\/api\/metrics\/(dashboard|models)(\?[A-Za-z0-9_=&%.:\/+-]*)?$/;

/**
 * True for the two dashboard API paths only (never another origin or path).
 * @param {unknown} url
 */
export function isMetricsUrl(url) {
  return typeof url === "string" && API_RE.test(url) && !url.includes("..");
}

/**
 * Chart specs by id from API bodies (later bodies do not overwrite earlier ids).
 * @param {any[]} bodies
 * @returns {Map<string, any>}
 */
export function chartsById(bodies) {
  const out = new Map();
  for (const body of bodies) {
    const charts = body && Array.isArray(body.charts) ? body.charts : [];
    for (const spec of charts) {
      if (spec && typeof spec.id === "string" && !out.has(spec.id)) out.set(spec.id, spec);
    }
  }
  return out;
}

async function fetchJSON(url, signal) {
  const response = await fetch(url, {
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw new Error(`${response.status}`);
  return response.json();
}

function drawAll(root, specs) {
  let drawn = 0;
  root.querySelectorAll("[data-metrics-chart]").forEach((figure) => {
    const canvas = figure.querySelector("[data-chart-canvas]");
    const spec = specs.get(figure.getAttribute("data-metrics-chart") || "");
    if (!canvas || !spec || spec.empty) return;
    const model = buildChartModel(spec, { width: canvas.clientWidth, height: canvas.clientHeight });
    renderChart(canvas, model, { legend: figure.querySelector("[data-chart-legend]") });
    drawn++;
  });
  return drawn;
}

function setStatus(root, text) {
  const status = root.querySelector("#metrics-status");
  if (status) status.textContent = text;
}

async function init() {
  const root = document.getElementById("metrics-root");
  if (!root) return;
  root.querySelectorAll("table[data-metrics-sortable]").forEach((table) => attachSort(table));
  const urls = [root.dataset.dashboardUrl, root.dataset.modelsUrl].filter(isMetricsUrl);
  if (!urls.length) return;
  const controller = new AbortController();
  window.addEventListener("pagehide", () => controller.abort(), { once: true });
  let specs;
  try {
    specs = chartsById(await Promise.all(urls.map((u) => fetchJSON(u, controller.signal))));
  } catch (err) {
    if (err && err.name === "AbortError") return;
    // The data tables under each chart still show every number.
    setStatus(root, "The charts could not be loaded. The data tables below each chart still show the numbers.");
    return;
  }
  const drawn = drawAll(root, specs);
  setStatus(root, drawn ? `${drawn} charts drawn.` : "");
  let timer = 0;
  window.addEventListener("resize", () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => drawAll(root, specs), 150);
  });
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
}
