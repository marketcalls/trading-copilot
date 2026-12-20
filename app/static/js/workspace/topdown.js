// Chart layouts: a single chart, or the top-down stack (default M / W / D /
// 1H, saved in app_settings) as tabs or as a 2x2 grid. Each chart is its own
// ChartView with its own DrawingController, and each shows only the
// annotations whose visible_on includes its timeframe.

import { clear, h } from "./dom.js";
import { ChartView } from "./view.js";

export const LAYOUTS = Object.freeze(["single", "topdown_tabs", "topdown_grid"]);
const GRID_SLOTS = 4;

export class LayoutManager {
  /**
   * @param {HTMLElement} root
   * @param {{
   *   symbol: string, exchange: string, timeframe: string, layout: string,
   *   stack: string[], labels: Record<string, string>,
   *   showRejected: () => boolean,
   *   indicators: import("./indicators.js").IndicatorList,
   *   initialRange?: {from: number, to: number} | null,
   *   tickSize?: number | null,
   *   onViewport?: (view: ChartView) => void,
   *   onActiveTimeframe?: (tf: string) => void,
   * }} ctx
   */
  constructor(root, ctx) {
    this.root = root;
    this.ctx = ctx;
    /** @type {ChartView[]} */
    this.views = [];
    this.activeTab = ctx.stack[0] || ctx.timeframe;
  }

  label(code) {
    return this.ctx.labels[code] || code;
  }

  /** The timeframe actions such as Demo proposals apply to. */
  get activeTimeframe() {
    if (this.ctx.layout === "topdown_tabs") return this.activeTab;
    return this.ctx.timeframe;
  }

  destroyViews() {
    for (const view of this.views) view.destroy();
    this.views = [];
  }

  async render() {
    this.destroyViews();
    clear(this.root);
    const layout = LAYOUTS.includes(this.ctx.layout) ? this.ctx.layout : "single";
    if (layout === "topdown_tabs") return this.renderTabs();
    if (layout === "topdown_grid") return this.renderGrid();
    return this.renderSingle();
  }

  makeView(container, timeframe, heightClass, primary) {
    const view = new ChartView(container, {
      symbol: this.ctx.symbol,
      exchange: this.ctx.exchange,
      timeframe,
      label: this.label(timeframe),
      heightClass,
      showRejected: this.ctx.showRejected,
      indicators: this.ctx.indicators,
      initialRange: primary ? this.ctx.initialRange : null,
      tickSize: this.ctx.tickSize ?? null,
      onViewport: primary ? this.ctx.onViewport : undefined,
    });
    this.views.push(view);
    return view;
  }

  async renderSingle() {
    const view = this.makeView(this.root, this.ctx.timeframe, "h-[34rem]", true);
    await view.start();
  }

  async renderTabs() {
    const stack = this.ctx.stack.length ? this.ctx.stack : [this.ctx.timeframe];
    if (!stack.includes(this.activeTab)) this.activeTab = stack[0];
    const bar = h("div", { class: "mb-2 flex gap-1", role: "tablist", "aria-label": "Top-down timeframes" });
    const panel = h("div", { role: "tabpanel" });
    for (const code of stack) {
      const selected = code === this.activeTab;
      const tab = h("button", {
        type: "button",
        role: "tab",
        "aria-selected": selected ? "true" : "false",
        class: selected ? "btn-primary btn-sm" : "btn-secondary btn-sm",
        text: this.label(code),
        dataset: { tf: code },
      });
      tab.addEventListener("click", () => {
        if (code === this.activeTab) return;
        this.activeTab = code;
        if (this.ctx.onActiveTimeframe) this.ctx.onActiveTimeframe(code);
        void this.render();
      });
      bar.append(tab);
    }
    this.root.append(bar, panel);
    // One chart at a time: a chart inside a hidden tab has no size to draw in.
    const view = this.makeView(panel, this.activeTab, "h-[32rem]", false);
    await view.start();
  }

  async renderGrid() {
    const stack = (this.ctx.stack.length ? this.ctx.stack : [this.ctx.timeframe]).slice(0, GRID_SLOTS);
    const grid = h("div", { class: "grid grid-cols-1 gap-2 lg:grid-cols-2" });
    this.root.append(grid);
    const views = stack.map((code) => {
      const cell = h("div");
      grid.append(cell);
      return this.makeView(cell, code, "h-[20rem]", false);
    });
    await Promise.allSettled(views.map((v) => v.start()));
  }

  reloadAnnotations() {
    return Promise.allSettled(this.views.map((v) => v.reloadAnnotations()));
  }

  renderIndicators() {
    return Promise.allSettled(this.views.map((v) => v.renderIndicators()));
  }

  focusAnnotation(id) {
    for (const view of this.views) if (view.focusAnnotation(id)) return true;
    return false;
  }

  setTheme(theme, chartThemeValue) {
    for (const view of this.views) view.setTheme(theme, chartThemeValue);
  }
}
