// Bars for one chart, from our own /api/bars (never OpenAlgoDataFeed, which
// would send the OpenAlgo key from the browser).
//
// The first load lets the server pick its default range for the timeframe.
// Scrolling left to the oldest bar asks the chart's history loader for more:
// we request the same span again, ending just before the oldest loaded bar,
// and prepend. Bars are finished bars from the server, custom timeframes
// included; the chart never rebuckets them. The newest bar may still be
// forming, which the server reports per bar (`incomplete`) and in the
// X-Last-Bar-Incomplete header; it is handed to the chart as forming.

import { ApiError, query, request } from "./api.js";

// COPILOT_HISTORY_FLOOR default (2000-01-01 UTC): the server never looks back
// further, so paging stops there instead of asking for empty ranges.
const HISTORY_FLOOR = 946684800;
// Two empty pages in a row mean the broker has no older history.
const MAX_EMPTY_PAGES = 2;
const MIN_SPAN = 86400 * 5;

/** @typedef {{time: number, open: number, high: number, low: number, close: number, volume?: number, oi?: number, incomplete?: boolean, session_truncated?: boolean}} Bar */

export class BarsLoader {
  /**
   * @param {{symbol: string, exchange: string, timeframe: string}} key
   * @param {{onStatus?: (status: {lastIncomplete: boolean, partial: boolean, count: number, error?: string}) => void}} [hooks]
   */
  constructor(key, hooks = {}) {
    this.key = key;
    this.hooks = hooks;
    /** @type {Bar[]} */
    this.bars = [];
    this.lastIncomplete = false;
    this.partial = false;
    this.exhausted = false;
    this.loadingOlder = false;
    this.emptyPages = 0;
    this.span = 0;
    this.controller = new AbortController();
  }

  get times() {
    return this.bars.map((b) => b.time);
  }

  barAt(time) {
    const bars = this.bars;
    let lo = 0;
    let hi = bars.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (bars[mid].time === time) return bars[mid];
      if (bars[mid].time < time) lo = mid + 1;
      else hi = mid - 1;
    }
    return null;
  }

  async fetch(from, to) {
    const url =
      "/api/bars" +
      query({
        symbol: this.key.symbol,
        exchange: this.key.exchange,
        interval: this.key.timeframe,
        from,
        to,
      });
    const { data, headers } = await request("GET", url, undefined, {
      signal: this.controller.signal,
    });
    const bars = Array.isArray(data) ? data.filter(validBar) : [];
    return {
      bars,
      lastIncomplete: headers.get("X-Last-Bar-Incomplete") === "true",
      partial: headers.get("X-Bars-Partial") === "true",
    };
  }

  /** First load: the server's default range for this timeframe. */
  async loadInitial() {
    const result = await this.fetch(null, null);
    this.bars = result.bars;
    this.lastIncomplete =
      result.lastIncomplete || Boolean(this.bars.length && this.bars[this.bars.length - 1].incomplete);
    this.partial = result.partial;
    if (this.bars.length > 1) {
      this.span = Math.max(MIN_SPAN, this.bars[this.bars.length - 1].time - this.bars[0].time);
    } else {
      this.span = MIN_SPAN;
    }
    this.report();
    return this.bars;
  }

  /**
   * Older bars ending before the oldest loaded one. Returns the new bars, or
   * an empty list when nothing older exists.
   */
  async loadOlder() {
    if (this.exhausted || this.loadingOlder || !this.bars.length) return [];
    const oldest = this.bars[0].time;
    if (oldest <= HISTORY_FLOOR) {
      this.exhausted = true;
      return [];
    }
    this.loadingOlder = true;
    try {
      const from = Math.max(HISTORY_FLOOR, oldest - this.span);
      const result = await this.fetch(from, oldest - 1);
      const older = result.bars.filter((b) => b.time < oldest);
      if (!older.length) {
        this.emptyPages += 1;
        // Widen the next request: an empty page may just be a long holiday
        // or a gap in a sparse instrument.
        this.span *= 2;
        if (this.emptyPages >= MAX_EMPTY_PAGES || from <= HISTORY_FLOOR) this.exhausted = true;
        return [];
      }
      this.emptyPages = 0;
      this.bars = older.concat(this.bars);
      this.report();
      return older;
    } finally {
      this.loadingOlder = false;
    }
  }

  report(error) {
    if (this.hooks.onStatus) {
      this.hooks.onStatus({
        lastIncomplete: this.lastIncomplete,
        partial: this.partial,
        count: this.bars.length,
        error,
      });
    }
  }

  destroy() {
    this.controller.abort();
  }
}

/** Strip our extra flags: the chart takes plain OHLCV bars. */
export function chartBars(bars) {
  return bars.map((b) => ({
    time: b.time,
    open: b.open,
    high: b.high,
    low: b.low,
    close: b.close,
    volume: b.volume ?? 0,
  }));
}

function validBar(b) {
  return (
    b &&
    Number.isFinite(b.time) &&
    Number.isFinite(b.open) &&
    Number.isFinite(b.high) &&
    Number.isFinite(b.low) &&
    Number.isFinite(b.close)
  );
}

/**
 * Load bars into a chart series and wire history paging.
 * @param {any} chart
 * @param {any} series
 * @param {BarsLoader} loader
 * @param {{onPrepend?: (older: Bar[]) => void, onError?: (message: string, err?: unknown) => void}} [hooks]
 */
export async function attachBars(chart, series, loader, hooks = {}) {
  const bars = await loader.loadInitial();
  series.setData(chartBars(bars), {
    confirmation: loader.lastIncomplete ? "forming" : "confirmed",
  });
  chart.fitContent();
  chart.setHistoryLoader(async () => {
    try {
      const older = await loader.loadOlder();
      if (older.length) {
        series.prependData(chartBars(older));
        if (hooks.onPrepend) hooks.onPrepend(older);
      }
      // Leaving the trigger disabled once history is exhausted stops the
      // chart from asking again on every pan to the left edge.
      if (!loader.exhausted) chart.historyLoadComplete();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      if (hooks.onError) hooks.onError(err instanceof ApiError ? err.message : String(err), err);
      chart.historyLoadComplete();
    }
  });
  return bars;
}

// Older pages loaded at most to cover the earliest annotation anchor. Each
// page doubles in span when empty, so a few pages reach far back; the bound
// keeps a very old anchor from paging the whole history in.
const MAX_COVERAGE_PAGES = 6;

/**
 * Page older bars into the chart until `time` is loaded (or history ends),
 * so annotations older than the default window sit on loaded bars and can
 * be reviewed in place.
 * @param {any} series
 * @param {BarsLoader} loader
 * @param {number} time
 * @param {{onPrepend?: (older: Bar[]) => void}} [hooks]
 * @returns {Promise<boolean>} whether any bars were added
 */
export async function extendTo(series, loader, time, hooks = {}) {
  let added = false;
  for (let page = 0; page < MAX_COVERAGE_PAGES; page += 1) {
    if (!loader.bars.length || loader.bars[0].time <= time || loader.exhausted) break;
    const before = loader.bars.length;
    const older = await loader.loadOlder();
    if (older.length) {
      series.prependData(chartBars(older));
      added = true;
    } else if (loader.bars.length === before && loader.loadingOlder) {
      break; // the chart's own history loader is paging; it will get there
    }
  }
  if (added && hooks.onPrepend) hooks.onPrepend([]);
  return added;
}
