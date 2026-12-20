// Chart creation, interval registration and theme sync.
//
// The server sends finished bars for every timeframe, custom ones included,
// so the chart never rebuckets. It still needs to know what each interval
// code means for its data context (drawing visibility, the magnet, axis
// labels), and some of our codes mean something else to the library:
//
// - The library's token grammar is case-insensitive, so a bare `M` would be
//   a minute. It returns null for `M` instead, and the host must register
//   the month explicitly (phase0-research b1, intervals.ts:104-128).
// - The registry keys codes in lower case, so registering `2M` (two months)
//   would also capture `2m` (two minutes). Multi-month codes are therefore
//   given their own chart-side code (`2MO`) instead of our code.
// - `Q` and `Y` are not built-in tokens at all.
// - Minute, hour, day and week codes (`75m`, `2h`, `2D`, `2W`) are built-in
//   fixed-length tokens and need nothing.

import { createChart, darkTheme, lightTheme, registerInterval, tryResolveInterval } from "./lib.js";

let intervalsRegistered = false;

/** Register the calendar codes our timeframes use. Idempotent. */
export function registerCopilotIntervals() {
  if (intervalsRegistered) return;
  intervalsRegistered = true;
  registerInterval({ code: "M", bucketing: { mode: "calendar", unit: "month" } });
  registerInterval({ code: "Q", bucketing: { mode: "calendar", unit: "quarter" } });
  registerInterval({ code: "Y", bucketing: { mode: "calendar", unit: "year" } });
}

const registeredMulti = new Set();

/**
 * The code the chart's data context uses for one of our timeframe codes, or
 * null when the library cannot express it (then the context names no
 * interval, which hides nothing).
 * @param {string} code
 */
export function chartIntervalCode(code) {
  registerCopilotIntervals();
  const months = /^(\d+)M$/.exec(code);
  if (months) {
    const n = Number(months[1]);
    if (n === 1) return "M";
    const chartCode = `${n}MO`;
    if (!registeredMulti.has(chartCode)) {
      registeredMulti.add(chartCode);
      registerInterval({ code: chartCode, bucketing: { mode: "calendar", unit: "month", count: n } });
    }
    return chartCode;
  }
  const years = /^(\d+)Y$/.exec(code);
  if (years && Number(years[1]) > 1) {
    const chartCode = `${years[1]}YR`;
    if (!registeredMulti.has(chartCode)) {
      registeredMulti.add(chartCode);
      registerInterval({
        code: chartCode,
        bucketing: { mode: "calendar", unit: "year", count: Number(years[1]) },
      });
    }
    return chartCode;
  }
  return tryResolveInterval(code) ? code : null;
}

/** "dark" when the app shell shows the dark theme, else "light". */
export function currentTheme() {
  return document.documentElement.classList.contains("dark") ? "dark" : "light";
}

/** @param {"light" | "dark"} theme */
export function chartTheme(theme) {
  return theme === "dark" ? darkTheme : lightTheme;
}

/**
 * Call `onChange(theme)` whenever the app's light/dark class flips (the theme
 * preference, or the OS setting while the preference is "system").
 * @returns {() => void} disposer
 */
export function watchTheme(onChange) {
  let last = currentTheme();
  const observer = new MutationObserver(() => {
    const next = currentTheme();
    if (next !== last) {
      last = next;
      onChange(next);
    }
  });
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
  return () => observer.disconnect();
}

/**
 * A chart for the workspace. Keyboard shortcuts are off: the human never
 * draws, and the default keymap would otherwise act on drawings.
 * @param {HTMLElement} el
 * @param {{theme?: "light" | "dark", tickSize?: number | null}} [options]
 */
export function createWorkspaceChart(el, options = {}) {
  registerCopilotIntervals();
  const theme = options.theme || currentTheme();
  const chartOptions = {
    theme: chartTheme(theme),
    shortcuts: false,
    branding: false,
    doubleClick: "reset",
    ariaLabel: "Price chart",
  };
  if (options.tickSize && options.tickSize > 0) {
    chartOptions.priceScale = { minMove: options.tickSize };
  }
  const chart = createChart(el, chartOptions);
  const series = chart.addSeries("candlestick");
  return { chart, series };
}

/**
 * Logical index range for a UTC time range on the loaded bars.
 * @param {{time: number}[]} bars
 * @param {{from: number, to: number}} range
 */
export function logicalRangeFor(bars, range) {
  if (!bars.length || !range) return null;
  const index = (t) => {
    let i = bars.findIndex((b) => b.time >= t);
    if (i < 0) i = bars.length - 1;
    return i;
  };
  const from = index(range.from);
  const to = index(range.to);
  return to > from ? { from, to } : null;
}

/**
 * The visible UTC time range of a chart, or null before data.
 * @param {any} chart
 */
export function visibleTimeRange(chart) {
  const bars = chart.primaryBars();
  const logical = chart.getVisibleLogicalRange();
  if (!bars.length || !logical) return null;
  const clamp = (i) => Math.min(bars.length - 1, Math.max(0, Math.round(i)));
  return { from: bars[clamp(logical.from)].time, to: bars[clamp(logical.to)].time };
}
