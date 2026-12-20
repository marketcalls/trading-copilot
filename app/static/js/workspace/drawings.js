// Agent annotations on one chart: rendering, the correction flow and the
// Accept / Reject popover.
//
// Binding rules (user decisions for Phase 3):
// - The human never draws. The headless DrawingController is built with the
//   modifier gestures off and no clipboard, `setTool` is never called, and no
//   key listener acts on drawings, so nothing creates, copies or deletes them.
// - The server is the source of truth, drawings included: annotations come
//   from /api/chart/annotations with the drawings the server's adapter built
//   (`native_themes`), and are written into the controller inside
//   `untracked()` (host acts, never undo steps), with a re-entrancy flag set
//   so the `draw:update` our own writes emit synchronously is ignored.
// - A drag emits exactly one `draw:update` on release, carrying the live
//   drawing with no "before". The shadow map keeps a structuredClone of each
//   drawing as last rendered; only the anchors that differ from it are sent
//   as moved, so an anchor the human did not touch keeps its stored time and
//   price even when it lies outside the bars this chart has loaded.
// - One correction at a time per drawing: while its /edit is in flight the
//   drawing is locked (not draggable) and further `draw:update` events for it
//   are dropped, so a second drag can never post a stale version.
// - Drawings that are not ours (no props.copilot) are ignored entirely.

import { ApiError, getJSON, postJSON, query } from "./api.js";
import { DrawingController } from "./lib.js";
import { announceAnnotationsChanged, showMessage } from "./dom.js";
import {
  annotationToNative,
  buildDecisionPayload,
  buildEditPayload,
  comparablePoints,
  copilotMeta,
  editPoints,
  hintText,
  isDeleted,
  isLabelId,
  isVisibleOn,
  LABEL_SUFFIX,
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

/** The annotation id a drawing id belongs to (a label companion maps to its line). */
function baseId(id) {
  return typeof id === "string" && id.endsWith(LABEL_SUFFIX) ? id.slice(0, -LABEL_SUFFIX.length) : id;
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
   *   tickSize?: number | null,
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
    /** @type {Set<string>} annotation ids whose correction is being saved */
    this.pending = new Set();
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

  /** `?theme=` for every call whose answer carries drawings. */
  themeQuery() {
    return query({ theme: this.theme });
  }

  /** Reload annotations for this chart from the server and render them. */
  async load() {
    const url =
      "/api/chart/annotations" +
      query({ ...this.key, include_rejected: this.showingRejected() ? 1 : 0, theme: this.theme });
    const body = await getJSON(url);
    const list = Array.isArray(body?.annotations) ? body.annotations : [];
    this.setAnnotations(list);
    return list;
  }

  /** Replace the whole set (already fetched, for example by the read-only mount). */
  setAnnotations(list) {
    const showRejected = this.showingRejected();
    this.annotations = new Map();
    for (const a of list) {
      if (!a || typeof a.id !== "string") continue;
      if (isDeleted(a)) continue;
      if (a.status === "rejected" && !showRejected) continue;
      if (!isVisibleOn(a, this.timeframe)) continue;
      this.annotations.set(a.id, a);
    }
    this.renderAll();
  }

  /** The earliest anchor time among the annotations shown (null when none). */
  earliestAnchor() {
    let earliest = null;
    for (const a of this.annotations.values()) {
      for (const p of a.points || []) {
        const t = Number(p.time);
        if (Number.isFinite(t) && (earliest === null || t < earliest)) earliest = t;
      }
    }
    return earliest;
  }

  editableFor(annotation) {
    // A drag is re-validated against the annotation's own timeframe bars, so
    // correcting is offered only on that timeframe's chart, and never while
    // an earlier correction of the same drawing is still being saved.
    return (
      !this.options.readOnly &&
      annotation.timeframe === this.timeframe &&
      !this.pending.has(annotation.id)
    );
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
    this.refreshPopover();
  }

  /** Re-render one annotation (after an edit, accept, reject or conflict). */
  renderOne(annotation) {
    if (isDeleted(annotation) || (annotation.status === "rejected" && !this.showingRejected())) {
      this.annotations.delete(annotation.id);
    } else if (isVisibleOn(annotation, this.timeframe)) {
      this.annotations.set(annotation.id, annotation);
    } else {
      this.annotations.delete(annotation.id);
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
    if (existing && this.pending.has(baseId(drawing.id))) {
      // The drawing shows the correction being saved: keep its geometry
      // (the server's answer renders it properly) and keep it locked.
      this.draw.update(drawing.id, { policy: drawing.policy }, { force: true });
      return;
    }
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

  /** Lock or unlock one drawing for dragging, untracked. */
  setLocked(id, locked) {
    if (!this.draw.get(id)) return;
    this.apply(() =>
      this.draw.update(id, { policy: { editable: !locked, selectable: true } }, { force: true }),
    );
  }

  async onDrawUpdate(payload) {
    if (this.applying || this.options.readOnly) return;
    const drawing = payload && payload.drawing;
    const meta = copilotMeta(drawing);
    if (!meta || isLabelId(drawing.id) || payload.history) return;
    const annotation = this.annotations.get(meta.annotation_id);
    if (!annotation) return;
    // A drag while the previous correction is in flight would post the
    // version that correction is about to replace.
    if (this.pending.has(annotation.id)) return;
    const rendered = this.shadow.get(annotation.id);
    const points = editPoints(annotation, drawing, rendered ? rendered.points : null, {
      times: this.options.loader.times,
      tickSize: this.options.tickSize ?? null,
    });
    if (samePoints(points, comparablePoints(annotation, annotation.points))) {
      // A click-and-release that moved nothing: put the drawing back exactly
      // where the server has it.
      this.renderOne(annotation);
      return;
    }
    this.pending.add(annotation.id);
    this.setLocked(annotation.id, true);
    let fresh = null;
    try {
      const body = await postJSON(
        `/api/chart/annotations/${encodeURIComponent(annotation.id)}/edit${this.themeQuery()}`,
        buildEditPayload(annotation, points),
      );
      fresh = annotationFrom(body);
      this.pending.delete(annotation.id);
      if (fresh) this.renderOne(fresh);
      else this.renderOne(annotation);
      if (fresh && fresh.version === annotation.version) {
        showMessage("Nothing changed: the drawing snapped back onto the same bars and prices.");
      } else {
        showMessage("Correction saved. The drawing is now marked edited.");
        announceAnnotationsChanged({ id: annotation.id, kind: "edited" });
      }
    } catch (err) {
      this.pending.delete(annotation.id);
      this.handleWriteError(err, annotation);
    }
  }

  handleWriteError(err, annotation) {
    if (err instanceof ApiError && err.status === 409) {
      const current = annotationFrom(err.body);
      this.renderOne(current || annotation);
      showMessage("That drawing changed on the server; showing the current version.", "error");
      announceAnnotationsChanged({ id: annotation.id, kind: "conflict" });
      return;
    }
    if (err instanceof ApiError && err.status === 404) {
      // Deleted meanwhile (cleared in another tab, or by the agent): drop the
      // ghost and let the chart and the panel reload.
      this.annotations.delete(annotation.id);
      this.renderAll();
      showMessage("That drawing was removed on the server.", "error");
      announceAnnotationsChanged({ id: annotation.id, kind: "deleted" });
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
        `/api/chart/annotations/${encodeURIComponent(current.id)}/${action}${this.themeQuery()}`,
        buildDecisionPayload(current, action === "reject" ? reason : ""),
      );
      const fresh = annotationFrom(body);
      if (fresh) this.renderOne(fresh);
      if (action === "reject" || (fresh && fresh.status === "rejected")) this.closePopover();
      announceAnnotationsChanged({ id: current.id, kind: action });
    } catch (err) {
      if (err instanceof ApiError && (err.status === 409 || err.status === 404)) {
        const message =
          err.status === 404
            ? "That drawing was removed on the server."
            : "Changed on the server: review the current version and try again.";
        // The re-render below can rebuild or hide the popover, so the message
        // also goes to the status line, where it is always visible.
        showMessage(message, "error");
        const latest = err.status === 409 ? annotationFrom(err.body) : null;
        if (latest) this.renderOne(latest);
        else if (err.status === 404) {
          this.annotations.delete(current.id);
          this.renderAll();
        }
        announceAnnotationsChanged({ id: current.id, kind: "conflict" });
        throw new Error(message);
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
    this.showPopover(annotation, { fromSelection: true });
  }

  /** After a re-render: keep an open popover in step with the fresh copy. */
  refreshPopover() {
    if (!this.popover || !this.popover.current) return;
    const fresh = this.annotations.get(this.popover.current.id);
    if (fresh) this.showPopover(fresh, { fromSelection: false });
    else this.popover.hide();
  }

  showPopover(annotation, { fromSelection = false } = {}) {
    if (!this.popover) return;
    const shown = this.popover.current;
    const unchanged =
      this.popover.visible &&
      shown &&
      shown.id === annotation.id &&
      shown.version === annotation.version &&
      shown.status === annotation.status;
    if (unchanged && !fromSelection) {
      // Same drawing, same version: only follow it. A rebuild would wipe a
      // reason being typed and the two-step reject state.
      this.popover.place(this.anchorFor(annotation.id));
      return;
    }
    this.popover.show(
      annotation,
      this.anchorFor(annotation.id),
      { editable: this.editableFor(annotation), timeframe: this.timeframe },
      { focus: fromSelection },
    );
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
    // Every annotation carries the server's drawings for both themes, so a
    // theme switch needs no round trip.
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
