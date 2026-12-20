// Indicators on the chart. Values always come from the openalgo SDK on the
// server (compute_indicator through /api/chart/indicators/{id}/series); the
// browser's built-in indicators are never used, so what the human sees is
// exactly what the agent reasons on.
//
// - IndicatorPicker: search plus category filter over the catalogue JSON,
//   then a parameter form built from the indicator's description.
// - IndicatorList: the saved chart indicators for the symbol (add, remove).
// - IndicatorRenderer: plots each output with chart.addSeries, line or
//   histogram, on the price pane ("overlay") or a pane of its own ("pane").
//   Only prices go on the price pane (see `plottable`).

import { deleteJSON, getJSON, postJSON, query } from "./api.js";
import { clear, h, showMessage } from "./dom.js";
import { cleanText } from "./native.js";

const LIGHT_COLORS = ["#2563eb", "#d97706", "#7c3aed", "#0891b2", "#db2777", "#65a30d"];
const DARK_COLORS = ["#60a5fa", "#fbbf24", "#a78bfa", "#22d3ee", "#f472b6", "#a3e635"];
const MAX_RESULTS = 60;

let catalogue = null;

async function loadCatalogue() {
  if (!catalogue) catalogue = getJSON("/indicators?format=json");
  try {
    return await catalogue;
  } catch (err) {
    catalogue = null;
    throw err;
  }
}

export class IndicatorPicker {
  /**
   * @param {HTMLElement} root container from the template (#ws-ind-picker)
   * @param {{onAdd: (spec: {name: string, params: Record<string, unknown>, onlyThisTimeframe: boolean}) => Promise<void>}} hooks
   */
  constructor(root, hooks) {
    this.root = root;
    this.hooks = hooks;
    this.search = root.querySelector("[data-ind-search]");
    this.category = root.querySelector("[data-ind-category]");
    this.list = root.querySelector("[data-ind-results]");
    this.form = root.querySelector("[data-ind-form]");
    this.data = null;
    this.search?.addEventListener("input", () => this.renderList());
    this.category?.addEventListener("change", () => this.renderList());
  }

  async open() {
    this.root.classList.remove("hidden");
    if (!this.data) {
      try {
        this.data = await loadCatalogue();
      } catch (err) {
        showMessage(`Indicator catalogue unavailable: ${err.message || err}`, "error");
        return;
      }
      this.fillCategories();
    }
    this.renderList();
    this.search?.focus();
  }

  close() {
    this.root.classList.add("hidden");
  }

  toggle() {
    if (this.root.classList.contains("hidden")) void this.open();
    else this.close();
  }

  fillCategories() {
    if (!this.category) return;
    clear(this.category);
    this.category.append(h("option", { value: "", text: "All categories" }));
    for (const cat of this.data.categories || []) {
      this.category.append(
        h("option", { value: cat.key, text: `${cat.label} (${cat.count})` }),
      );
    }
  }

  renderList() {
    if (!this.data || !this.list) return;
    const needle = (this.search?.value || "").trim().toLowerCase();
    const category = this.category?.value || "";
    const items = (this.data.indicators || []).filter((ind) => {
      if (!ind.available) return false;
      if (category && ind.category !== category) return false;
      if (!needle) return true;
      return (
        ind.name.toLowerCase().includes(needle) ||
        String(ind.display_name || "").toLowerCase().includes(needle)
      );
    });
    clear(this.list);
    for (const ind of items.slice(0, MAX_RESULTS)) {
      const button = h(
        "button",
        {
          type: "button",
          class:
            "flex w-full items-center justify-between gap-2 rounded px-2 py-1 text-left " +
            "hover:bg-slate-100 dark:hover:bg-slate-800",
        },
        [
          h("span", { class: "truncate", text: ind.display_name || ind.name }),
          h("span", { class: "text-2xs muted", text: ind.plot === "overlay" ? "price" : "pane" }),
        ],
      );
      button.addEventListener("click", () => void this.showForm(ind.name));
      this.list.append(button);
    }
    if (!items.length) this.list.append(h("p", { class: "px-2 py-1 muted", text: "No match." }));
  }

  async showForm(name) {
    if (!this.form) return;
    let spec;
    try {
      spec = await getJSON(`/indicators/${encodeURIComponent(name)}?format=json`);
    } catch (err) {
      showMessage(`Could not describe ${name}: ${err.message || err}`, "error");
      return;
    }
    clear(this.form);
    this.form.classList.remove("hidden");
    this.form.append(
      h("div", { class: "mb-1 font-medium", text: spec.display_name || spec.name }),
      h("p", { class: "mb-2 text-2xs muted", text: cleanText(spec.description, 200) }),
    );
    const fields = [];
    for (const param of spec.params || []) {
      const field = paramField(param);
      fields.push(field);
      this.form.append(field.row);
    }
    const only = h("input", { type: "checkbox", class: "checkbox" });
    this.form.append(
      h("label", { class: "mt-1 flex items-center gap-2 text-xs" }, [only, "Only on this timeframe"]),
    );
    const add = h("button", { type: "button", class: "btn-primary btn-sm mt-2", text: "Add to chart" });
    add.addEventListener("click", async () => {
      const params = {};
      for (const field of fields) {
        const value = field.read();
        if (value !== undefined) params[field.name] = value;
      }
      add.disabled = true;
      try {
        await this.hooks.onAdd({ name: spec.name, params, onlyThisTimeframe: only.checked });
        this.form.classList.add("hidden");
        this.close();
      } catch (err) {
        showMessage(`Indicator not added: ${err.message || err}`, "error");
      } finally {
        add.disabled = false;
      }
    });
    this.form.append(add);
  }
}

/** One parameter input from describe_indicator's param dict. */
function paramField(param) {
  const id = `ws-p-${param.name}`;
  const label = h("label", { class: "label", for: id, text: param.name });
  let input;
  let read;
  if (Array.isArray(param.enum)) {
    input = h("select", { id, class: "select" });
    for (const option of param.enum) {
      const opt = h("option", { value: String(option), text: String(option) });
      if (option === param.default) opt.selected = true;
      input.append(opt);
    }
    read = () => {
      const match = param.enum.find((o) => String(o) === input.value);
      return match === undefined ? input.value : match;
    };
  } else if (param.type === "bool") {
    input = h("input", { id, type: "checkbox", class: "checkbox" });
    input.checked = Boolean(param.default);
    read = () => input.checked;
  } else if (param.type === "int" || param.type === "float") {
    input = h("input", {
      id,
      type: "number",
      class: "input",
      step: param.type === "int" ? 1 : "any",
      min: param.min,
      max: param.max,
    });
    if (param.default !== null && param.default !== undefined) input.value = String(param.default);
    read = () => {
      if (input.value === "") return undefined;
      const n = Number(input.value);
      return Number.isFinite(n) ? (param.type === "int" ? Math.trunc(n) : n) : undefined;
    };
  } else {
    input = h("input", { id, type: "text", class: "input", maxlength: 100 });
    if (param.default !== null && param.default !== undefined) input.value = String(param.default);
    read = () => (input.value === "" ? undefined : input.value);
  }
  return { name: param.name, read, row: h("div", { class: "mb-1" }, [label, input]) };
}

/** Saved chart indicators for one symbol. */
export class IndicatorList {
  /** @param {{symbol: string, exchange: string}} key */
  constructor(key) {
    this.key = key;
    this.items = [];
  }

  async load() {
    const body = await getJSON("/api/chart/indicators" + query(this.key));
    this.items = Array.isArray(body) ? body : Array.isArray(body?.indicators) ? body.indicators : [];
    return this.items;
  }

  async add(name, params, scopeTimeframe) {
    await postJSON("/api/chart/indicators", {
      ...this.key,
      name,
      params,
      scope_timeframe: scopeTimeframe,
    });
    return this.load();
  }

  async remove(id) {
    await deleteJSON(`/api/chart/indicators/${encodeURIComponent(id)}`);
    return this.load();
  }

  /** Indicators that apply to a chart of timeframe `tf`. */
  forTimeframe(tf) {
    return this.items.filter((i) => !i.scope_timeframe || i.scope_timeframe === tf);
  }
}

/** Plots SDK-computed indicator outputs on one chart. */
export class IndicatorRenderer {
  /** @param {any} chart */
  constructor(chart) {
    this.chart = chart;
    this.series = [];
    this.theme = "light";
    this.generation = 0;
  }

  clear() {
    for (const s of this.series) {
      try {
        s.remove();
      } catch {
        // Already gone with its pane.
      }
    }
    this.series = [];
    // Drop the study panes, last first so indices stay valid; the primary
    // price pane is never removable.
    const primary = this.chart.primaryPaneIndex();
    for (let i = this.chart.panes().length - 1; i >= 0; i -= 1) {
      if (i !== primary) this.chart.removePane(i, { force: true });
    }
  }

  /**
   * Fetch and plot every indicator for this timeframe and bar range.
   * @param {any[]} indicators
   * @param {string} timeframe
   * @param {{from: number, to: number} | null} range
   * @param {"light" | "dark"} theme
   */
  async render(indicators, timeframe, range, theme) {
    const generation = ++this.generation;
    this.theme = theme;
    const results = await Promise.all(
      indicators.map(async (ind) => {
        try {
          const body = await getJSON(
            `/api/chart/indicators/${encodeURIComponent(ind.id)}/series` +
              query({ timeframe, from: range?.from, to: range?.to }),
          );
          return { ind, body };
        } catch (err) {
          return { ind, error: err.message || String(err) };
        }
      }),
    );
    // A newer render (timeframe switch, paging) started while this one waited.
    if (generation !== this.generation || this.chart.isDestroyed) return;
    this.clear();
    const errors = [];
    results.forEach((result, n) => {
      if (result.error) {
        errors.push(`${result.ind.name}: ${result.error}`);
        return;
      }
      this.plot(result.body, n);
    });
    if (errors.length) showMessage(`Some indicators could not be computed. ${errors.join("; ")}`, "error");
  }

  plot(body, n) {
    const outputs = (Array.isArray(body?.outputs) ? body.outputs : []).filter(plottable);
    const colors = this.theme === "dark" ? DARK_COLORS : LIGHT_COLORS;
    let paneIndex = null;
    outputs.forEach((out, k) => {
      const color = colors[(n + k) % colors.length];
      const options = { style: seriesStyle(out, color, body.name) };
      if (out.pane === "pane") {
        // One new pane per indicator, shared by all of its outputs.
        if (paneIndex === null) paneIndex = this.chart.panes().length;
        options.paneIndex = paneIndex;
      }
      const type = out.kind === "histogram" ? "histogram" : "line";
      const series = this.chart.addSeries(type, options);
      series.setData(points(out.data));
      this.series.push(series);
    });
  }
}

/**
 * Whether an output may be plotted where the server says. A state output
 * (+1/-1) or a raw signal flag (1.0) on the price pane would stretch the
 * price axis down to zero and flatten the candles, so neither is ever added
 * there; the server sends signals on the price pane already priced at the
 * bar high or low (`value_kind: "price"`).
 */
export function plottable(out) {
  if (!out || out.kind === "state") return false;
  if (out.pane === "overlay" && out.value_kind && out.value_kind !== "price") return false;
  return true;
}

function seriesStyle(out, color, name) {
  const title = cleanText(`${name || ""} ${out.name || ""}`.trim(), 40);
  const style = { color, title, lineWidth: 1.5, lastValueVisible: true, priceLineVisible: false };
  if (out.kind === "markers") return { ...style, markersOnly: true, markerRadius: 3 };
  return style;
}

/** SDK values to chart points; missing values become gaps, not zeros. */
export function points(data) {
  if (!Array.isArray(data)) return [];
  return data
    .filter((p) => p && Number.isFinite(p.time))
    .map((p) => (Number.isFinite(p.value) ? { time: p.time, value: p.value } : { time: p.time }));
}

/**
 * Render the active indicator chips with a remove button each.
 * @param {HTMLElement} el
 * @param {any[]} items
 * @param {(id: string) => void} onRemove
 */
export function renderIndicatorChips(el, items, onRemove) {
  clear(el);
  for (const item of items) {
    const params = item.params && typeof item.params === "object" ? Object.values(item.params) : [];
    const text = cleanText(`${item.name}${params.length ? ` (${params.join(", ")})` : ""}`, 60);
    const remove = h("button", {
      type: "button",
      class: "ml-1 text-slate-400 hover:text-red-600",
      "aria-label": `Remove ${text}`,
      text: "x",
    });
    remove.addEventListener("click", () => onRemove(String(item.id)));
    el.append(
      h("span", { class: "badge-neutral", "data-testid": "ws-ind-chip" }, [
        text,
        item.scope_timeframe ? ` [${cleanText(item.scope_timeframe, 8)}]` : "",
        remove,
      ]),
    );
  }
}
