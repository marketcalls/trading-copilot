// Agent annotations on one chart: rendering, the correction flow and the
// Accept / Reject popover.
//
// Binding rules (user decisions for Phase 3):
// - The human never draws. The headless DrawingController is built with the
//   modifier gestures off and no clipboard, `setTool` is never called, and no
//   key listener is installed, so nothing creates, copies or deletes drawings.
// - The server is the source of truth. Annotations come from
//   /api/chart/annotations and are written into the controller inside
//   `untracked()` (host acts, never undo steps), with a re-entrancy flag set
//   so the `draw:update` our own writes emit synchronously is ignored.
// - A drag emits exactly one `draw:update` on release, carrying the live
//   drawing with no "before". A shadow map of structuredClone copies keeps the
//   last rendered state; the drag is posted to /edit as {version, points} and
//   the server's answer (or, on 409, its current copy) is rendered back.
// - Drawings that are not ours (no props.copilot) are ignored entirely.

import { ApiError, getJSON, postJSON, query } from "./api.js";
import { DrawingController } from "./lib.js";
import { announceAnnotationsChanged, showMessage } from "./dom.js";
import {
  annotationToNative,
  buildDecisionPayload,
  buildEditPayload,
  cleanText,
  comparablePoints,
  copilotMeta,
  editPoints,
  isLabelId,
  isVisibleOn,
  samePoints,
} from "./native.js";
import { AnnotationPopover } from "./popover.js";
import { registerSwingTool } from "./swing-tool.js";
import { currentTheme } from "./chart.js";

const CONTROLLER_OPTIONS = Object.freeze({
  // Weak magnet: a handle dropped near a bar's high or low lands on it, one
  // dropped in open space stays where it was let go.
  magnet: "weak",
  gestures: { dragCopy: false, boxSelect: false, measure: false },
  clipboard: null,
  clipboardFallbackToMemory: false,
  stayInDrawingMode: false,
});

/** The annotation in a server answer: bare, or wrapped as {annotation} / {current}. */
export function annotationFrom(body) {
  if (!body || typeof body !== "object") return null;
  if (typeof body.id === "string" && Array.isArray(body.points)) return body;
  for (const key of ["annotation", "current"]) {
    const inner = body[key];
    if (inner && typeof inner === "object" && typeof inner.id === "string") return inner;
  }
  return null;
}

/**
 * The nearest-bar hint of a refused edit, as text. The server sends
 * `hints.nearest_bar_times: [{time, label}]` (labels in IST) when an anchor
 * time is not a bar of the annotation's timeframe.
 */
export function hintText(body) {
  const hints = body && typeof body === "object" ? body.hints : null;
  if (!hints || typeof hints !== "object") return "";
  const times = Array.isArray(hints.nearest_bar_times) ? hints.nearest_bar_times : [];
  const labels = times
    .map((t) => (t && typeof t === "object" ? cleanText(t.label || t.time, 40) : cleanText(t, 40)))
    .filter(Boolean)
    .slice(0, 4);
  return labels.length ? ` Nearest bars: ${labels.join(", ")}.` : "";
}

export class AnnotationLayer {
  /**
   * @param {any} chart
   * @param {{
   *   symbol: string, exchange: string, timeframe: string,
   *   host: HTMLElement,
   *   loader: {times: number[], barAt: (t: number) => any},
   *   showRejected?: () => boolean,
   *   readOnly?: boolean,
   * }} options
   */
  constructor(chart, options) {
    // Before any add or restore: a drawing with an unknown tool id does not render.
    registerSwingTool();
    this.chart = chart;
    this.options = options;
    this.timeframe = options.timeframe;
    this.theme = currentTheme();
    this.draw = new DrawingController(chart, CONTROLLER_OPTIONS);
    /** @type {Map<string, any>} normalized annotations by id */
    this.annotations = new Map();
    /** @type {Map<string, any>} structuredClone of each native drawing as last rendered */
    this.shadow = new Map();
    this.applying = false;
    this.disposers = [];
    this.popover = options.readOnly
      ? null
      : new AnnotationPopover(options.host, {
          onAccept: (a) => this.decide(a, "accept"),
          onReject: (a, reason) => this.decide(a, "reject", reason),
          onClose: () => this.closePopover(),
        });
    this.disposers.push(chart.on("draw:update", (payload) => this.onDrawUpdate(payload)));
    this.disposers.push(chart.on("drawing:select", (payload) => this.onSelect(payload)));
    const follow = () => this.repositionPopover();
    this.disposers.push(chart.on("pan", follow), chart.on("zoom", follow), chart.on("resize", follow));
  }

  get key() {
    return {
      symbol: this.options.symbol,
      exchange: this.options.exchange,
      timeframe: this.timeframe,
    };
  }

  /** Reload annotations for this chart from the server and render them. */
  async load() {
    const showRejected = this.options.showRejected ? this.options.showRejected() : false;
    const url =
      "/api/chart/annotations" +
      query({ ...this.key, include_rejected: showRejected ? 1 : 0 });
    const body = await getJSON(url);
    const list = Array.isArray(body?.annotations) ? body.annotations : [];
    this.setAnnotations(list);
  }

  /** Replace the whole set (already fetched, for example by the read-only mount). */
  setAnnotations(list) {
    const showRejected = this.options.showRejected ? this.options.showRejected() : false;
    this.annotations = new Map();
    for (const a of list) {
      if (!a || typeof a.id !== "string") continue;
      if (a.deleted_at) continue;
      if (a.status === "rejected" && !showRejected) continue;
      if (!isVisibleOn(a, this.timeframe)) continue;
      this.annotations.set(a.id, a);
    }
    this.renderAll();
  }

  editableFor(annotation) {
    // A drag is re-validated against the annotation's own timeframe bars, so
    // correcting is offered only on that timeframe's chart.
    return !this.options.readOnly && annotation.timeframe === this.timeframe;
  }

  natives(annotation) {
    return annotationToNative(annotation, {
      theme: this.theme,
      editable: this.editableFor(annotation),
      fallbackPrice: (time) => {
        const bar = this.options.loader.barAt(time);
        return bar ? bar.close : this.lastClose();
      },
    });
  }

  lastClose() {
    const times = this.options.loader.times;
    if (!times.length) return null;
    const bar = this.options.loader.barAt(times[times.length - 1]);
    return bar ? bar.close : null;
  }

  /** Write every annotation into the controller; remove what is gone. */
  renderAll() {
    const desired = new Map();
    for (const annotation of this.annotations.values()) {
      for (const drawing of this.natives(annotation)) desired.set(drawing.id, drawing);
    }
    this.apply(() => {
      for (const drawing of [...this.draw.drawings()]) {
        if (!desired.has(drawing.id) && this.owns(drawing)) {
          this.draw.remove(drawing.id, { force: true });
          this.shadow.delete(drawing.id);
        }
      }
      for (const drawing of desired.values()) this.upsert(drawing);
    });
    if (this.popover && this.popover.current) {
      const fresh = this.annotations.get(this.popover.current.id);
      if (fresh) this.showPopover(fresh);
      else this.popover.hide();
    }
  }

  /** Re-render one annotation (after an edit, accept, reject or conflict). */
  renderOne(annotation) {
    if (annotation.deleted_at || (annotation.status === "rejected" && !this.showingRejected())) {
      this.annotations.delete(annotation.id);
    } else {
      this.annotations.set(annotation.id, annotation);
    }
    this.renderAll();
  }

  showingRejected() {
    return this.options.showRejected ? this.options.showRejected() : false;
  }

  owns(drawing) {
    return Boolean(copilotMeta(drawing)) || Boolean(drawing.props && drawing.props.copilotLabel);
  }

  upsert(drawing) {
    const existing = this.draw.get(drawing.id);
    if (existing) {
      const patch = {
        points: drawing.points,
        style: drawing.style,
        props: drawing.props,
        policy: drawing.policy,
        visible: true,
      };
      // `text` merges on update, so a label that went away is blanked
      // explicitly. Only the tools that carry text get the key at all.
      if (drawing.text || existing.text) patch.text = drawing.text ?? { value: "" };
      this.draw.update(drawing.id, patch, { force: true });
    } else {
      this.draw.add(drawing);
    }
    this.shadow.set(drawing.id, structuredClone(drawing));
  }

  /** Run controller writes as host acts, ignoring the events they emit. */
  apply(fn) {
    this.applying = true;
    try {
      this.draw.untracked(fn);
    } finally {
      this.applying = false;
    }
  }

  async onDrawUpdate(payload) {
    if (this.applying || this.options.readOnly) return;
    const drawing = payload && payload.drawing;
    const meta = copilotMeta(drawing);
    if (!meta || isLabelId(drawing.id) || payload.history) return;
    const annotation = this.annotations.get(meta.annotation_id);
    if (!annotation) return;
    const points = editPoints(annotation, drawing, this.options.loader.times);
    if (samePoints(points, comparablePoints(annotation, annotation.points))) {
      // A click-and-release that moved nothing past the bar grid: put the
      // drawing back exactly where the server has it.
      this.renderOne(annotation);
      return;
    }
    try {
      const body = await postJSON(
        `/api/chart/annotations/${encodeURIComponent(annotation.id)}/edit`,
        buildEditPayload(annotation, points),
      );
      const fresh = annotationFrom(body);
      if (fresh) this.renderOne(fresh);
      showMessage("Correction saved. The drawing is now marked edited.");
      announceAnnotationsChanged({ id: annotation.id, kind: "edited" });
    } catch (err) {
      this.handleWriteError(err, annotation);
    }
  }

  handleWriteError(err, annotation) {
    if (err instanceof ApiError && err.status === 409) {
      const current = annotationFrom(err.body);
      if (current) this.renderOne(current);
      else this.renderOne(annotation);
      showMessage("That drawing changed on the server; showing the current version.", "error");
      announceAnnotationsChanged({ id: annotation.id, kind: "conflict" });
      return;
    }
    // Refused or failed: put the drawing back where the server has it.
    this.renderOne(annotation);
    const message = err instanceof ApiError ? err.message + hintText(err.body) : String(err);
    showMessage(`Correction not saved: ${message}`, "error");
  }

  async decide(annotation, action, reason) {
    const current = this.annotations.get(annotation.id) || annotation;
    try {
      const body = await postJSON(
        `/api/chart/annotations/${encodeURIComponent(current.id)}/${action}`,
        buildDecisionPayload(current, action === "reject" ? reason : ""),
      );
      const fresh = annotationFrom(body);
      if (fresh) this.renderOne(fresh);
      if (action === "reject" || (fresh && fresh.status === "rejected")) this.closePopover();
      announceAnnotationsChanged({ id: current.id, kind: action });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const latest = annotationFrom(err.body);
        if (latest) this.renderOne(latest);
        announceAnnotationsChanged({ id: current.id, kind: "conflict" });
        throw new Error("Changed on the server: review the current version and try again.");
      }
      throw err;
    }
  }

  onSelect(payload) {
    if (!this.popover) return;
    const ids = payload && Array.isArray(payload.ids) ? payload.ids : [];
    if (ids.length !== 1) {
      this.popover.hide();
      return;
    }
    const meta = copilotMeta(this.draw.get(ids[0]));
    const annotation = meta ? this.annotations.get(meta.annotation_id) : null;
    if (!annotation) {
      this.popover.hide();
      return;
    }
    this.showPopover(annotation);
  }

  showPopover(annotation) {
    if (!this.popover) return;
    this.popover.show(annotation, this.anchorFor(annotation.id), {
      editable: this.editableFor(annotation),
      timeframe: this.timeframe,
    });
  }

  /** The drawing's anchors in container px, which the popover keeps clear of. */
  anchorFor(id) {
    const pts = this.draw.screenPoints(id);
    return pts && pts.length ? pts : null;
  }

  repositionPopover() {
    if (this.popover && this.popover.visible && this.popover.current) {
      this.popover.place(this.anchorFor(this.popover.current.id));
    }
  }

  closePopover() {
    if (this.popover) this.popover.hide();
    this.draw.select(null);
  }

  /** Select an annotation by id (from the side panel). */
  focus(id) {
    if (!this.annotations.has(id)) return false;
    this.draw.select(id);
    return true;
  }

  /** @param {"light" | "dark"} theme */
  setTheme(theme) {
    this.theme = theme;
    this.renderAll();
  }

  destroy() {
    for (const off of this.disposers) {
      try {
        off();
      } catch {
        // The chart may already be destroyed; its listeners went with it.
      }
    }
    this.disposers = [];
    if (this.popover) this.popover.destroy();
    this.draw.destroy();
  }
}
