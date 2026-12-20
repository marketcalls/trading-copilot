// Chart layouts: a single chart, or the top-down stack (default M / W / D /
// 1H, saved in app_settings) as tabs or as a 2x2 grid. Each chart is its own
// ChartView with its own DrawingController, and each shows only the
// annotations whose visible_on includes its timeframe.
//
// One active timeframe at a time, and it is the workspace timeframe: the
// selected tab, or the highlighted grid cell, is what the toolbar dropdown,
// the URL, the saved state, Demo proposals, the side panel and "only on this
// timeframe" indicators all act on. Changing it here reports it through
// `onActiveTimeframe` so the workspace keeps those in step.

import { clear, h } from "./dom.js";
import { ChartView } from "./view.js";

export const LAYOUTS = Object.freeze(["single", "topdown_tabs", "topdown_grid"]);
const GRID_SLOTS = 4;
const ACTIVE_CELL = ["ring-2", "ring-blue-500", "ring-offset-1", "dark:ring-blue-400", "dark:ring-offset-slate-950"];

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
   *   onBarsLoaded?: (view: ChartView) => void,
   * }} ctx
   */
  constructor(root, ctx) {
    this.root = root;
    this.ctx = ctx;
    /** @type {ChartView[]} */
    this.views = [];
    this.destroyed = false;
    // The workspace timeframe opens its own tab or cell when it has one.
    this.activeTab = ctx.timeframe;
    this.activeCell = ctx.timeframe;
  }

  label(code) {
    return this.ctx.labels[code] || code;
  }

  /** The timeframe actions such as Demo proposals apply to. */
  get activeTimeframe() {
    if (this.ctx.layout === "topdown_tabs") return this.activeTab;
    if (this.ctx.layout === "topdown_grid") return this.activeCell;
    return this.ctx.timeframe;
  }

  /** The view showing `tf`, if any. */
  viewFor(tf) {
    return this.views.find((v) => v.timeframe === tf) || null;
  }

  destroyViews() {
    for (const view of this.views) view.destroy();
    this.views = [];
  }

  destroy() {
    this.destroyed = true;
    this.destroyViews();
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
      onBarsLoaded: this.ctx.onBarsLoaded,
    });
    this.views.push(view);
    return view;
  }

  /** Report a new active timeframe to the workspace. */
  activate(code) {
    this.ctx.timeframe = code;
    if (this.ctx.onActiveTimeframe) this.ctx.onActiveTimeframe(code);
  }

  async renderSingle() {
    const view = this.makeView(this.root, this.ctx.timeframe, "h-[34rem]", true);
    await view.start();
  }

  /** The stack as tabs; the workspace timeframe gets a tab of its own if it is not in it. */
  tabCodes() {
    const stack = this.ctx.stack.length ? [...this.ctx.stack] : [];
    if (this.ctx.timeframe && !stack.includes(this.ctx.timeframe)) stack.push(this.ctx.timeframe);
    return stack;
  }

  async renderTabs() {
    const codes = this.tabCodes();
    if (!codes.includes(this.activeTab)) this.activeTab = codes[0];
    const bar = h("div", { class: "mb-2 flex gap-1", role: "tablist", "aria-label": "Top-down timeframes" });
    const panelId = "ws-tabpanel";
    const panel = h("div", { role: "tabpanel", id: panelId, "aria-labelledby": `ws-tab-${this.activeTab}` });
    for (const code of codes) {
      const selected = code === this.activeTab;
      const tab = h("button", {
        type: "button",
        role: "tab",
        id: `ws-tab-${code}`,
        "aria-selected": selected ? "true" : "false",
        "aria-controls": panelId,
        tabindex: selected ? "0" : "-1",
        class: selected ? "btn-primary btn-sm" : "btn-secondary btn-sm",
        text: this.label(code),
        dataset: { tf: code },
      });
      tab.addEventListener("click", () => {
        if (code === this.activeTab) return;
        this.activeTab = code;
        this.activate(code);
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
    const fallback = !stack.includes(this.activeCell);
    if (fallback) this.activeCell = stack[0];
    const cells = new Map();
    const views = stack.map((code) => {
      const cell = h("div", {
        class: "rounded-md",
        "data-testid": "ws-grid-cell",
        dataset: { tf: code },
        "aria-label": `${this.label(code)} chart`,
        role: "group",
      });
      cells.set(code, cell);
      // Any pointer or keyboard interaction with a chart makes it the active
      // one (capture phase: the chart itself stops some events).
      const choose = () => this.selectCell(code, cells);
      cell.addEventListener("pointerdown", choose, true);
      cell.addEventListener("focusin", choose);
      grid.append(cell);
      return this.makeView(cell, code, "h-[20rem]", false);
    });
    this.markCells(cells);
    // The workspace timeframe was not in the grid: the first cell is the
    // active one now, and the workspace follows it.
    if (fallback && this.activeCell) this.activate(this.activeCell);
    await Promise.allSettled(views.map((v) => v.start()));
  }

  selectCell(code, cells) {
    if (code === this.activeCell) return;
    this.activeCell = code;
    this.markCells(cells);
    this.activate(code);
  }

  markCells(cells) {
    for (const [code, cell] of cells) {
      const active = code === this.activeCell;
      for (const cls of ACTIVE_CELL) cell.classList.toggle(cls, active);
      if (active) cell.setAttribute("aria-current", "true");
      else cell.removeAttribute("aria-current");
    }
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
