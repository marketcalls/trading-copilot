// A read-only chart for later chat blocks (Phase 5): the Analyst agent's
// answer can carry bars, annotations and indicator series, and the chat
// renders them with this mount. Nothing on it can be dragged, accepted or
// rejected, it makes no requests of its own, and no popover is shown.
//
//   import { mountReadOnlyChart } from "/static/js/workspace/readonly.js";
//   const handle = mountReadOnlyChart(el, { bars, annotations, indicators, timeframe: "D" });
//   handle.destroy();
//
// - bars: [{time, open, high, low, close, volume?, incomplete?}] as /api/bars returns them
// - annotations: annotations as GET /api/chart/annotations returns them, with
//   the server's drawings (`native_themes`); this mount draws exactly those,
//   in the page's theme, and follows a light/dark switch without a request
// - indicators: series bodies as GET /api/chart/indicators/{id}/series returns them
//   ({name, outputs:[{name, kind, pane, data}]})

import { chartIntervalCode, chartTheme, createWorkspaceChart, currentTheme, watchTheme } from "./chart.js";
import { chartBars } from "./data.js";
import { AnnotationLayer } from "./drawings.js";
import { IndicatorRenderer } from "./indicators.js";

/**
 * @param {HTMLElement} el an element with a size (the chart fills it)
 * @param {{bars: any[], annotations?: any[], indicators?: any[], timeframe?: string, symbol?: string, exchange?: string}} data
 * @returns {{chart: any, destroy: () => void}}
 */
export function mountReadOnlyChart(el, data) {
  const bars = Array.isArray(data.bars) ? data.bars : [];
  const times = bars.map((b) => b.time);
  const byTime = new Map(bars.map((b) => [b.time, b]));
  const timeframe = data.timeframe || (data.annotations && data.annotations[0]?.timeframe) || "D";
  if (getComputedStyle(el).position === "static") el.classList.add("relative");
  const { chart, series } = createWorkspaceChart(el);
  const interval = chartIntervalCode(timeframe);
  chart.setDataContext({
    symbol: data.symbol,
    exchange: data.exchange,
    ...(interval ? { interval } : {}),
  });
  const last = bars[bars.length - 1];
  series.setData(chartBars(bars), { confirmation: last && last.incomplete ? "forming" : "confirmed" });
  chart.fitContent();

  const layer = new AnnotationLayer(chart, {
    symbol: data.symbol || "",
    exchange: data.exchange || "",
    timeframe,
    host: el,
    readOnly: true,
    loader: { times, barAt: (t) => byTime.get(t) || null },
    showRejected: () => false,
  });
  layer.setAnnotations(Array.isArray(data.annotations) ? data.annotations : []);

  const renderer = new IndicatorRenderer(chart);
  const plotIndicators = (theme) => {
    renderer.clear();
    renderer.theme = theme;
    (data.indicators || []).forEach((body, n) => renderer.plot(body, n));
  };
  plotIndicators(currentTheme());

  const stopTheme = watchTheme((theme) => {
    chart.setTheme(chartTheme(theme));
    layer.setTheme(theme);
    plotIndicators(theme);
  });

  return {
    chart,
    destroy() {
      stopTheme();
      layer.destroy();
      if (!chart.isDestroyed) chart.destroy();
    },
  };
}
