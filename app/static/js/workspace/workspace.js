// Workspace page entry (templates/workspace.html).
//
// Reads the page's initial values from data attributes on #ws-root, merges
// the saved chart state from GET /api/chart/state, and wires the toolbar:
// symbol and exchange, timeframe, layout, indicators, show rejected, Demo
// proposals and Clear agent proposals. Layout, timeframe and the visible
// range are saved back with PUT /api/chart/state (409 on a stale version is
// retried once with the server's version).
//
// The workspace timeframe is one value: the dropdown, the URL, the saved
// state, the selected top-down tab or grid cell, the side panel, Demo
// proposals and Clear agent proposals all use it.

import { ApiError, getJSON, postJSON, putJSON, query } from "./api.js";
import { chartTheme, watchTheme } from "./chart.js";
import { contractEntries } from "./contract.js";
import { announceAnnotationsChanged, clear, h, showMessage } from "./dom.js";
import { IndicatorList, IndicatorPicker, renderIndicatorChips } from "./indicators.js";
import { cleanText } from "./native.js";
import { LAYOUTS, LayoutManager } from "./topdown.js";
import { openConfirm } from "/static/js/modal.js";

const VIEWPORT_SAVE_MS = 1500;
const RELOAD_DEBOUNCE_MS = 150;

function parseJSONAttr(value, fallback) {
  try {
    const parsed = JSON.parse(value || "");
    return parsed ?? fallback;
  } catch {
    return fallback;
  }
}

function byId(id) {
  return document.getElementById(id);
}

class Workspace {
  constructor(root) {
    const ds = root.dataset;
    /** @type {[string, string][]} */
    this.timeframes = parseJSONAttr(ds.timeframes, []);
    this.labels = Object.fromEntries(this.timeframes);
    this.state = {
      symbol: ds.symbol || "",
      exchange: ds.exchange || "NSE",
      timeframe: ds.tf || "D",
      layout: "single",
      stack: parseJSONAttr(ds.stack, []),
      visibleRange: null,
      version: null,
      tickSize: null,
    };
    this.tfExplicit = ds.tfExplicit === "true";
    this.showRejected = byId("ws-show-rejected");
    this.layout = null;
    this.indicators = null;
    this.viewportTimer = 0;
    this.reloadTimer = 0;
    // Bumped by every symbol load: an answer for an older load is dropped.
    this.loadSeq = 0;
    this.demoRunning = false;
    /** @type {Promise<unknown>} state saves, chained so they never race */
    this.saveChain = Promise.resolve();
  }

  async start() {
    this.bindControls();
    watchTheme((theme) => this.layout && this.layout.setTheme(theme, chartTheme(theme)));
    document.body.addEventListener("copilot:annotations-changed", () => this.scheduleReload());
    // Raised by the side panel's own answers (HX-Trigger): the panel is
    // already fresh, only the charts reload.
    document.body.addEventListener("copilot:chart-reload", () => this.scheduleReload());
    // The Analyst pinned or removed an indicator (chat 'chart_changed').
    document.body.addEventListener("copilot:indicators-changed", () => void this.reloadIndicators());
    // The chat panel (static/js/chat/) asks for the chart on screen and opens
    // its chart blocks here. Both are events, so neither module imports the
    // other's internals.
    document.body.addEventListener("copilot:workspace-context", (event) =>
      this.describe(/** @type {CustomEvent} */ (event).detail),
    );
    document.body.addEventListener("copilot:open-in-workspace", (event) =>
      this.openInstrument(/** @type {CustomEvent} */ (event).detail),
    );
    await this.loadSymbol({ explicitTimeframe: this.tfExplicit });
  }

  /**
   * Answer "copilot:workspace-context" (dispatched synchronously): what the
   * user is looking at, and the active chart for the chat's snapshot.
   * @param {Record<string, unknown>} detail filled in place
   */
  describe(detail) {
    if (!detail || typeof detail !== "object") return;
    const timeframe = this.layout ? this.layout.activeTimeframe : this.state.timeframe;
    const view = this.layout ? this.layout.viewFor(timeframe) : null;
    detail.symbol = this.state.symbol;
    detail.exchange = this.state.exchange;
    detail.timeframe = timeframe;
    detail.layout = this.state.layout;
    detail.visible_range = (view && !view.destroyed && view.visibleRange()) || this.state.visibleRange;
    detail.chart = view && view.chart && !view.chart.isDestroyed ? view.chart : null;
  }

  /**
   * "Open in workspace" from a chat chart block: load that instrument and
   * timeframe into the main chart.
   * @param {{symbol?: string, exchange?: string, timeframe?: string}} detail
   */
  openInstrument(detail) {
    const symbol = cleanText(detail && detail.symbol, 64).toUpperCase();
    const exchange = String((detail && detail.exchange) || "");
    const known = Array.from(byId("ws-exchange")?.options || []).some((o) => o.value === exchange);
    if (!symbol || !known) {
      showMessage("That chart's instrument cannot be opened here.", "error");
      return;
    }
    const tf = String((detail && detail.timeframe) || "");
    this.state.symbol = symbol;
    this.state.exchange = exchange;
    if (this.labels[tf]) this.state.timeframe = tf;
    this.updateUrl();
    void this.loadSymbol({ explicitTimeframe: Boolean(this.labels[tf]) });
  }

  /** Load the saved state, indicators and charts for the current symbol. */
  async loadSymbol({ explicitTimeframe }) {
    const seq = ++this.loadSeq;
    const stale = () => seq !== this.loadSeq;
    const requested = this.state.timeframe;
    void this.loadContract(stale);
    await this.fetchState();
    if (stale()) return;
    if (explicitTimeframe && this.labels[requested]) {
      if (this.state.timeframe !== requested) {
        this.state.timeframe = requested;
        void this.saveState({ timeframe: requested });
      }
    }
    if (!this.labels[this.state.timeframe] && this.timeframes.length) {
      this.state.timeframe = this.labels.D ? "D" : this.timeframes[0][0];
    }
    this.syncControls();
    this.indicators = new IndicatorList({ symbol: this.state.symbol, exchange: this.state.exchange });
    const indicators = this.indicators;
    try {
      await indicators.load();
    } catch (err) {
      if (!stale()) showMessage(`Chart indicators unavailable: ${err.message || err}`, "error");
    }
    if (stale()) return;
    this.renderChips();
    await this.renderCharts();
    if (stale()) return;
    announceAnnotationsChanged({ kind: "symbol" });
  }

  /**
   * The underlying and current-month contract line (decision 15): shown only
   * for a derivatives instrument, with a link that loads the other one.
   * @param {() => boolean} stale
   */
  async loadContract(stale) {
    const line = byId("ws-contract");
    if (!line) return;
    const current = { symbol: this.state.symbol, exchange: this.state.exchange };
    let body = null;
    try {
      body = await getJSON("/api/contracts/current-month" + query(current));
    } catch {
      body = null; // the chart works without the line
    }
    if (stale()) return;
    const { entries, note } = contractEntries(body, current);
    clear(line);
    line.hidden = entries.length === 0;
    if (!entries.length) return;
    entries.forEach((entry, index) => {
      if (index) line.append(" / ");
      const name = `${entry.exchange} ${entry.symbol}`;
      const target = entry.current
        ? h("span", { class: "font-mono font-medium", "aria-current": "true", text: name })
        : h("a", {
            href: `/workspace${query({ symbol: entry.symbol, exchange: entry.exchange })}`,
            class: "font-mono",
            dataset: { contractRole: entry.role },
            text: name,
            onclick: (event) => {
              event.preventDefault();
              this.openInstrument({ symbol: entry.symbol, exchange: entry.exchange });
            },
          });
      line.append(`${entry.label}: `, target);
      if (entry.detail) line.append(` (${entry.detail})`);
    });
    if (note) line.append(h("span", { class: "muted", text: ` ${note}` }));
  }

  async fetchState() {
    this.state.tickSize = null;
    const key = { symbol: this.state.symbol, exchange: this.state.exchange };
    try {
      const body = await getJSON("/api/chart/state" + query(key));
      this.applyState(body);
    } catch (err) {
      // A first visit, or the state API not ready: the page defaults stand.
      this.state.version = null;
      if (!(err instanceof ApiError && err.status === 404)) {
        showMessage(`Saved chart state unavailable: ${err.message || err}`, "error");
      }
    }
  }

  applyState(body) {
    if (!body || typeof body !== "object") return;
    // An answer for another instrument (a quick symbol switch whose answers
    // arrived out of order) must not leak its timeframe, layout, range,
    // version or tick size into this one.
    const same = (a, b) => String(a || "").toUpperCase() === String(b || "").toUpperCase();
    if (!same(body.symbol, this.state.symbol) || !same(body.exchange, this.state.exchange)) return;
    if (typeof body.timeframe === "string" && body.timeframe) this.state.timeframe = body.timeframe;
    if (LAYOUTS.includes(body.layout)) this.state.layout = body.layout;
    if (Array.isArray(body.topdown_stack) && body.topdown_stack.length) {
      this.state.stack = body.topdown_stack.map(String);
    }
    const range = body.visible_range;
    this.state.visibleRange =
      range && Number.isFinite(range.from) && Number.isFinite(range.to) ? range : null;
    if (Number.isInteger(body.version)) this.state.version = body.version;
    // The instrument tick (cached by the server once known): the price axis
    // and the drag magnet then keep to the same grid the server snaps to.
    this.state.tickSize = Number.isFinite(body.tick_size) && body.tick_size > 0 ? body.tick_size : null;
  }

  /**
   * PUT a partial state, one save at a time: two saves started together
   * (a layout switch that also moves the active timeframe) would otherwise
   * both carry the same version and the second would always conflict.
   */
  saveState(change) {
    const symbol = this.state.symbol;
    const exchange = this.state.exchange;
    this.saveChain = this.saveChain.then(() => {
      // A save queued for an instrument the page has since left is dropped.
      if (symbol !== this.state.symbol || exchange !== this.state.exchange) return undefined;
      return this.putState(change);
    });
    return this.saveChain;
  }

  /**
   * One PUT. A stale version gets the server's current one and the same
   * change is sent once more: the change is the user's latest intent.
   */
  async putState(change, retry = true) {
    const body = {
      symbol: this.state.symbol,
      exchange: this.state.exchange,
      ...change,
      version: this.state.version ?? 0,
    };
    try {
      const saved = await putJSON("/api/chart/state", body);
      if (saved && Number.isInteger(saved.version)) this.state.version = saved.version;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && retry) {
        const current = err.body && (err.body.current || err.body.state || err.body);
        if (current && Number.isInteger(current.version)) {
          this.state.version = current.version;
          await this.putState(change, false);
          return;
        }
      }
      showMessage(`Chart state not saved: ${err.message || err}`, "error");
    }
  }

  bindControls() {
    byId("ws-symbol-form")?.addEventListener("submit", (event) => {
      event.preventDefault();
      const symbol = cleanText(byId("ws-symbol").value, 64).toUpperCase();
      const exchange = byId("ws-exchange").value;
      if (!symbol) return;
      this.state.symbol = symbol;
      this.state.exchange = exchange;
      this.updateUrl();
      void this.loadSymbol({ explicitTimeframe: false });
    });
    byId("ws-timeframe")?.addEventListener("change", (event) => {
      const tf = event.target.value;
      if (!this.labels[tf] || tf === this.state.timeframe) return;
      this.state.timeframe = tf;
      this.state.visibleRange = null;
      this.updateUrl();
      this.syncPanelInputs();
      // The old timeframe's visible range means nothing on the new one.
      void this.saveState({ timeframe: tf, visible_range: null });
      void this.renderCharts();
      announceAnnotationsChanged({ kind: "timeframe" });
    });
    for (const button of document.querySelectorAll("[data-layout]")) {
      button.addEventListener("click", () => {
        const layout = button.getAttribute("data-layout");
        if (!LAYOUTS.includes(layout) || layout === this.state.layout) return;
        this.state.layout = layout;
        this.syncControls();
        void this.saveState({ layout });
        void this.renderCharts();
      });
    }
    // The charts and the side panel both follow the toggle (the panel's
    // hx-include sends the checkbox).
    this.showRejected?.addEventListener("change", () =>
      announceAnnotationsChanged({ kind: "show-rejected" }),
    );
    byId("ws-demo")?.addEventListener("click", () => void this.demo());
    byId("ws-clear")?.addEventListener("click", () => void this.clearAgent());
    const picker = new IndicatorPicker(byId("ws-ind-picker"), {
      onAdd: (spec) => this.addIndicator(spec),
    });
    byId("ws-ind-toggle")?.addEventListener("click", () => picker.toggle());
    byId("ws-ind-close")?.addEventListener("click", () => picker.close());
    // The row's title button (keyboard reachable), or a click elsewhere on
    // the row, selects the drawing on the chart.
    byId("ws-panel")?.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target || !this.layout) return;
      const button = target.closest("[data-focus-annotation]");
      if (button) {
        const found = this.layout.focusAnnotation(button.getAttribute("data-focus-annotation"));
        if (!found) showMessage("That drawing is not on the chart shown; open its timeframe.", "error");
        return;
      }
      if (target.closest("button, a, form, input, textarea, select")) return;
      const row = target.closest("[data-annotation-id]");
      if (row) this.layout.focusAnnotation(row.getAttribute("data-annotation-id"));
    });
  }

  syncControls() {
    const symbol = byId("ws-symbol");
    if (symbol) symbol.value = this.state.symbol;
    const exchange = byId("ws-exchange");
    if (exchange) exchange.value = this.state.exchange;
    const tf = byId("ws-timeframe");
    if (tf) tf.value = this.state.timeframe;
    for (const button of document.querySelectorAll("[data-layout]")) {
      const active = button.getAttribute("data-layout") === this.state.layout;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      button.classList.toggle("btn-primary", active);
      button.classList.toggle("btn-secondary", !active);
    }
    const stack = byId("ws-stack");
    if (stack) stack.textContent = this.state.stack.map((c) => this.labels[c] || c).join(" / ");
    this.syncPanelInputs();
  }

  /** The HTMX panel reads symbol, exchange and timeframe from hidden inputs. */
  syncPanelInputs() {
    const set = (id, value) => {
      const input = byId(id);
      if (input) input.value = value;
    };
    set("ws-panel-symbol", this.state.symbol);
    set("ws-panel-exchange", this.state.exchange);
    set("ws-panel-timeframe", this.layout ? this.layout.activeTimeframe : this.state.timeframe);
  }

  updateUrl() {
    const url = `/workspace${query({
      symbol: this.state.symbol,
      exchange: this.state.exchange,
      tf: this.state.timeframe,
    })}`;
    window.history.replaceState(null, "", url);
  }

  async renderCharts() {
    // A pending viewport save belongs to the charts about to be destroyed.
    window.clearTimeout(this.viewportTimer);
    if (this.layout) this.layout.destroy();
    this.layout = new LayoutManager(byId("ws-charts"), {
      symbol: this.state.symbol,
      exchange: this.state.exchange,
      timeframe: this.state.timeframe,
      layout: this.state.layout,
      stack: this.state.stack,
      labels: this.labels,
      showRejected: () => Boolean(this.showRejected && this.showRejected.checked),
      indicators: this.indicators,
      initialRange: this.state.visibleRange,
      tickSize: this.state.tickSize,
      onViewport: (view) => this.scheduleViewportSave(view),
      onActiveTimeframe: (tf) => this.setActiveTimeframe(tf),
      onBarsLoaded: () => this.updateDemoButton(),
    });
    this.syncPanelInputs();
    this.updateDemoButton();
    await this.layout.render();
    this.updateDemoButton();
  }

  /** A tab or grid cell became active: it is the workspace timeframe now. */
  setActiveTimeframe(tf) {
    if (this.labels[tf] && tf !== this.state.timeframe) {
      this.state.timeframe = tf;
      this.state.visibleRange = null;
      const select = byId("ws-timeframe");
      if (select) select.value = tf;
      this.updateUrl();
      void this.saveState({ timeframe: tf, visible_range: null });
    }
    this.syncPanelInputs();
    this.updateDemoButton();
    announceAnnotationsChanged({ kind: "timeframe" });
  }

  /** Demo proposals need bars: off while the active chart has none. */
  updateDemoButton() {
    const button = byId("ws-demo");
    if (!button || this.demoRunning) return;
    const view = this.layout ? this.layout.viewFor(this.layout.activeTimeframe) : null;
    const empty = Boolean(view && view.empty);
    button.disabled = empty;
    button.title = empty
      ? "No bars on this timeframe in the default range, so there is nothing to propose on"
      : "Creates agent-authored proposals from real bars so the correction flow can be tried before the Analyst agent exists";
  }

  scheduleViewportSave(view) {
    window.clearTimeout(this.viewportTimer);
    this.viewportTimer = window.setTimeout(() => {
      // The view may have been replaced (timeframe or layout change) since.
      if (view.destroyed) return;
      const range = view.visibleRange();
      if (!range) return;
      this.state.visibleRange = range;
      void this.saveState({ visible_range: range });
    }, VIEWPORT_SAVE_MS);
  }

  scheduleReload() {
    window.clearTimeout(this.reloadTimer);
    this.reloadTimer = window.setTimeout(() => {
      if (this.layout) void this.layout.reloadAnnotations();
    }, RELOAD_DEBOUNCE_MS);
  }

  renderChips() {
    const el = byId("ws-ind-active");
    if (!el || !this.indicators) return;
    renderIndicatorChips(el, this.indicators.items, (id) => void this.removeIndicator(id));
  }

  /** Reload the pinned indicators from the server and re-plot them. */
  async reloadIndicators() {
    const indicators = this.indicators;
    if (!indicators) return;
    try {
      await indicators.load();
    } catch (err) {
      showMessage(`Chart indicators unavailable: ${err.message || err}`, "error");
      return;
    }
    // A symbol switch while loading replaced the list: that load re-plots.
    if (indicators !== this.indicators) return;
    this.renderChips();
    await this.layout?.renderIndicators();
  }

  async addIndicator({ name, params, onlyThisTimeframe }) {
    const scope = onlyThisTimeframe ? this.layout?.activeTimeframe || this.state.timeframe : null;
    await this.indicators.add(name, params, scope);
    this.renderChips();
    await this.layout?.renderIndicators();
  }

  async removeIndicator(id) {
    try {
      await this.indicators.remove(id);
    } catch (err) {
      showMessage(`Indicator not removed: ${err.message || err}`, "error");
      return;
    }
    this.renderChips();
    await this.layout?.renderIndicators();
  }

  async demo() {
    const button = byId("ws-demo");
    if (button) button.disabled = true;
    this.demoRunning = true;
    try {
      const timeframe = this.layout ? this.layout.activeTimeframe : this.state.timeframe;
      const body = await postJSON("/api/chart/annotations/demo", {
        symbol: this.state.symbol,
        exchange: this.state.exchange,
        timeframe,
      });
      const created = Array.isArray(body?.created) ? body.created.length : 0;
      const rejected = Array.isArray(body?.rejected) ? body.rejected : [];
      let message = `Demo proposals: ${created} created on ${this.labels[timeframe] || timeframe}.`;
      if (rejected.length) {
        message += ` ${rejected.length} refused: ${rejected
          .slice(0, 3)
          .map((r) => cleanText(r.error, 120))
          .join("; ")}`;
      }
      showMessage(message, rejected.length && !created ? "error" : "info");
      announceAnnotationsChanged({ kind: "demo" });
    } catch (err) {
      showMessage(`Demo proposals failed: ${err.message || err}`, "error");
    } finally {
      this.demoRunning = false;
      if (button) button.disabled = false;
      this.updateDemoButton();
    }
  }

  /** Clear open agent proposals on the active timeframe only (like the panel button). */
  async clearAgent() {
    const button = byId("ws-clear");
    const timeframe = this.layout ? this.layout.activeTimeframe : this.state.timeframe;
    const label = this.labels[timeframe] || timeframe;
    const ok = await openConfirm({
      title: `Clear agent proposals on ${label}?`,
      body: "The agent proposals still waiting for review on this timeframe are removed. Accepted, edited and rejected drawings stay.",
      confirmLabel: "Clear proposals",
      opener: button,
    });
    if (!ok) return;
    if (button) button.disabled = true;
    try {
      const body = await postJSON("/api/chart/annotations/clear-agent", {
        symbol: this.state.symbol,
        exchange: this.state.exchange,
        timeframe,
      });
      // The server answers {cleared: [ids]}.
      const count = Array.isArray(body?.cleared) ? body.cleared.length : 0;
      showMessage(`Cleared ${count} open agent proposals on ${label}.`);
      announceAnnotationsChanged({ kind: "clear" });
    } catch (err) {
      showMessage(`Could not clear agent proposals: ${err.message || err}`, "error");
    } finally {
      if (button) button.disabled = false;
    }
  }
}

const root = document.getElementById("ws-root");
if (root) {
  void new Workspace(root).start();
}
