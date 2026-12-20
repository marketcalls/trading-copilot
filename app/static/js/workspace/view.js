// One live chart: bars, agent annotations and indicators for one symbol and
// timeframe. The single layout uses one view; the top-down layouts use one
// per timeframe of the stack, each with its own DrawingController.

import { ApiError } from "./api.js";
import {
  chartIntervalCode,
  createWorkspaceChart,
  currentTheme,
  logicalRangeFor,
  visibleTimeRange,
} from "./chart.js";
import { attachBars, BarsLoader } from "./data.js";
import { h } from "./dom.js";
import { AnnotationLayer } from "./drawings.js";
import { IndicatorRenderer } from "./indicators.js";

export class ChartView {
  /**
   * @param {HTMLElement} container
   * @param {{
   *   symbol: string, exchange: string, timeframe: string, label?: string,
   *   heightClass?: string,
   *   showRejected: () => boolean,
   *   indicators: import("./indicators.js").IndicatorList,
   *   initialRange?: {from: number, to: number} | null,
   *   tickSize?: number | null,
   *   onViewport?: (view: ChartView) => void,
   * }} options
   */
  constructor(container, options) {
    this.options = options;
    this.timeframe = options.timeframe;
    this.theme = currentTheme();
    this.destroyed = false;
    this.disposers = [];
    this.wrapper = h("div", {
      class: `relative w-full overflow-hidden rounded-md border border-slate-200 dark:border-slate-800 ${
        options.heightClass || "h-[32rem]"
      }`,
      "data-testid": "ws-chart",
      dataset: { timeframe: options.timeframe },
    });
    this.chartEl = h("div", { class: "absolute inset-0" });
    this.badge = h("div", {
      class:
        "pointer-events-none absolute left-2 top-1 z-10 flex gap-1 text-2xs font-medium " +
        "text-slate-500 dark:text-slate-400",
    });
    this.errorEl = h("div", {
      class:
        "absolute inset-x-4 top-10 z-10 hidden rounded border border-red-200 bg-red-50 p-2 text-xs " +
        "text-red-700 dark:border-red-900 dark:bg-red-950 dark:text-red-300",
      role: "alert",
    });
    this.wrapper.append(this.chartEl, this.badge, this.errorEl);
    // Read-only inspection hook for the browser tests and devtools: the view
    // hangs off its own element instead of a window global, so nothing on the
    // page can reach it without first holding the chart's DOM node.
    Object.defineProperty(this.wrapper, "copilotView", { value: this, enumerable: false });
    container.append(this.wrapper);
  }

  async start() {
    const { chart, series } = createWorkspaceChart(this.chartEl, {
      theme: this.theme,
      tickSize: this.options.tickSize ?? null,
    });
    this.chart = chart;
    this.series = series;
    const interval = chartIntervalCode(this.timeframe);
    chart.setDataContext({
      symbol: this.options.symbol,
      exchange: this.options.exchange,
      ...(interval ? { interval } : {}),
    });
    this.loader = new BarsLoader(
      { symbol: this.options.symbol, exchange: this.options.exchange, timeframe: this.timeframe },
      { onStatus: (status) => this.renderBadge(status) },
    );
    this.indicatorRenderer = new IndicatorRenderer(chart);
    this.layer = new AnnotationLayer(chart, {
      symbol: this.options.symbol,
      exchange: this.options.exchange,
      timeframe: this.timeframe,
      host: this.wrapper,
      loader: this.loader,
      showRejected: this.options.showRejected,
    });
    try {
      await attachBars(chart, series, this.loader, {
        onPrepend: () => void this.renderIndicators(),
        onError: (message) => this.showError(`Older bars could not be loaded: ${message}`),
      });
    } catch (err) {
      if (this.destroyed) return;
      this.showError(`Bars could not be loaded: ${err instanceof ApiError ? err.message : err}`);
      return;
    }
    if (this.destroyed) return;
    const range = logicalRangeFor(this.loader.bars, this.options.initialRange || null);
    if (range) chart.setVisibleLogicalRange(range);
    if (this.options.onViewport) {
      const notify = () => this.options.onViewport(this);
      this.disposers.push(chart.on("pan", notify), chart.on("zoom", notify));
    }
    await Promise.allSettled([this.reloadAnnotations(), this.renderIndicators()]);
  }

  renderBadge(status) {
    // replaceChildren would print a null child as the text "null", so the
    // optional badges are filtered out first.
    const parts = [
      h("span", { text: this.options.label || this.timeframe }),
      status.lastIncomplete ? h("span", { class: "badge-warning", text: "last bar forming" }) : null,
      status.partial ? h("span", { class: "badge-warning", text: "partial data" }) : null,
    ];
    this.badge.replaceChildren(...parts.filter(Boolean));
  }

  showError(message) {
    this.errorEl.textContent = message;
    this.errorEl.classList.remove("hidden");
  }

  async reloadAnnotations() {
    if (!this.layer || this.destroyed) return;
    try {
      await this.layer.load();
    } catch (err) {
      this.showError(`Annotations could not be loaded: ${err instanceof ApiError ? err.message : err}`);
    }
  }

  async renderIndicators() {
    if (!this.indicatorRenderer || this.destroyed || !this.loader.bars.length) return;
    const bars = this.loader.bars;
    const range = { from: bars[0].time, to: bars[bars.length - 1].time };
    await this.indicatorRenderer.render(
      this.options.indicators.forTimeframe(this.timeframe),
      this.timeframe,
      range,
      this.theme,
    );
  }

  focusAnnotation(id) {
    return this.layer ? this.layer.focus(id) : false;
  }

  visibleRange() {
    return this.chart ? visibleTimeRange(this.chart) : null;
  }

  /** @param {"light" | "dark"} theme */
  setTheme(theme, chartThemeValue) {
    this.theme = theme;
    if (!this.chart) return;
    this.chart.setTheme(chartThemeValue);
    // The agent palette is theme aware, so it is re-applied (untracked).
    if (this.layer) this.layer.setTheme(theme);
    void this.renderIndicators();
  }

  destroy() {
    this.destroyed = true;
    for (const off of this.disposers) {
      try {
        off();
      } catch {
        // Chart already gone.
      }
    }
    if (this.loader) this.loader.destroy();
    if (this.layer) this.layer.destroy();
    if (this.chart && !this.chart.isDestroyed) this.chart.destroy();
    this.wrapper.remove();
  }
}
