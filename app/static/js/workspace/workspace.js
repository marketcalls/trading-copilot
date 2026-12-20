// Workspace page entry (templates/workspace.html).
//
// Reads the page's initial values from data attributes on #ws-root, merges
// the saved chart state from GET /api/chart/state, and wires the toolbar:
// symbol and exchange, timeframe, layout, indicators, show rejected, Demo
// proposals and Clear agent proposals. Layout, timeframe and the visible
// range are saved back with PUT /api/chart/state (409 on a stale version is
// retried once with the server's version).

import { ApiError, getJSON, postJSON, putJSON, query } from "./api.js";
import { chartTheme, watchTheme } from "./chart.js";
import { announceAnnotationsChanged, showMessage } from "./dom.js";
import { IndicatorList, IndicatorPicker, renderIndicatorChips } from "./indicators.js";
import { cleanText } from "./native.js";
import { LAYOUTS, LayoutManager } from "./topdown.js";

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
  }

  async start() {
    this.bindControls();
    watchTheme((theme) => this.layout && this.layout.setTheme(theme, chartTheme(theme)));
    document.body.addEventListener("copilot:annotations-changed", () => this.scheduleReload());
    await this.loadSymbol({ explicitTimeframe: this.tfExplicit });
  }

  /** Load the saved state, indicators and charts for the current symbol. */
  async loadSymbol({ explicitTimeframe }) {
    const requested = this.state.timeframe;
    await this.fetchState();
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
    try {
      await this.indicators.load();
    } catch (err) {
      showMessage(`Chart indicators unavailable: ${err.message || err}`, "error");
    }
    this.renderChips();
    await this.renderCharts();
    announceAnnotationsChanged({ kind: "symbol" });
  }

  async fetchState() {
    this.state.tickSize = null;
    try {
      const body = await getJSON(
        "/api/chart/state" + query({ symbol: this.state.symbol, exchange: this.state.exchange }),
      );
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
   * PUT a partial state. A stale version gets the server's current one and
   * the same change is sent once more: the change is the user's latest intent.
   */
  async saveState(change, retry = true) {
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
          await this.saveState(change, false);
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
      void this.saveState({ timeframe: tf });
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
    // A click on an annotation row in the side panel selects it on the chart.
    byId("ws-panel")?.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target || target.closest("button, a, form, input, textarea, select")) return;
      const row = target.closest("[data-annotation-id]");
      if (row && this.layout) this.layout.focusAnnotation(row.getAttribute("data-annotation-id"));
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
    if (this.layout) this.layout.destroyViews();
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
      onActiveTimeframe: () => {
        this.syncPanelInputs();
        announceAnnotationsChanged({ kind: "timeframe" });
      },
    });
    this.syncPanelInputs();
    await this.layout.render();
  }

  scheduleViewportSave(view) {
    window.clearTimeout(this.viewportTimer);
    this.viewportTimer = window.setTimeout(() => {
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
      if (button) button.disabled = false;
    }
  }

  async clearAgent() {
    const button = byId("ws-clear");
    if (button) button.disabled = true;
    try {
      const body = await postJSON("/api/chart/annotations/clear-agent", {
        symbol: this.state.symbol,
        exchange: this.state.exchange,
      });
      // The server answers {cleared: [ids]}.
      const count = Array.isArray(body?.cleared) ? body.cleared.length : null;
      showMessage(count === null ? "Agent proposals cleared." : `Cleared ${count} agent proposals.`);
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
