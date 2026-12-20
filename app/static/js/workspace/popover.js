// The HTML popover shown beside a selected agent drawing: what it is, and
// Accept, Reject (with an optional reason) and Close. Positioned from the
// controller's screenPoints(id), which are container px, inside the chart's
// own positioned wrapper. It stops pointerdown so the chart's pointer capture
// does not swallow clicks on its buttons.

import { h, clear } from "./dom.js";
import { cleanText } from "./native.js";

const STATUS_BADGE = {
  proposed: "badge-info",
  accepted: "badge-success",
  edited: "badge-warning",
  rejected: "badge-neutral",
};

export class AnnotationPopover {
  /**
   * @param {HTMLElement} host positioned wrapper around the chart
   * @param {{onAccept: (a: any) => Promise<void>, onReject: (a: any, reason: string) => Promise<void>, onClose: () => void}} actions
   */
  constructor(host, actions) {
    this.host = host;
    this.actions = actions;
    this.current = null;
    this.busy = false;
    this.el = h("div", {
      class:
        "absolute z-20 hidden w-64 rounded-md border border-slate-200 bg-white p-3 text-xs shadow-lg " +
        "dark:border-slate-700 dark:bg-slate-900",
      role: "dialog",
      "aria-label": "Agent drawing",
      "data-testid": "ws-popover",
    });
    for (const type of ["pointerdown", "mousedown", "wheel", "contextmenu", "dblclick"]) {
      this.el.addEventListener(type, (event) => event.stopPropagation());
    }
    host.append(this.el);
  }

  /**
   * @param {any} annotation
   * @param {{x: number, y: number}[] | null} anchor the drawing's anchors in container px
   * @param {{editable: boolean, timeframe: string}} context
   */
  show(annotation, anchor, context) {
    this.current = annotation;
    clear(this.el);
    const status = annotation.status || "proposed";
    const title = cleanText(annotation.label) || cleanText(annotation.semantic, 40) || annotation.tool;
    this.el.append(
      h("div", { class: "mb-1 flex items-center justify-between gap-2" }, [
        h("span", { class: "truncate font-semibold", text: title }),
        h("span", { class: STATUS_BADGE[status] || "badge-neutral", text: status }),
      ]),
      h("div", {
        class: "muted",
        text: `${annotation.tool} | ${cleanText(annotation.semantic, 40)} | by ${annotation.author} | ${annotation.timeframe}`,
      }),
    );
    if (annotation.note) {
      this.el.append(h("p", { class: "mt-1", text: cleanText(annotation.note, 280) }));
    }
    if (!context.editable && status !== "rejected") {
      this.el.append(
        h("p", {
          class: "mt-1 muted",
          text: `Drawn on ${annotation.timeframe}: open that timeframe to drag or resize it.`,
        }),
      );
    } else if (status !== "rejected") {
      this.el.append(h("p", { class: "mt-1 muted", text: "Drag the drawing or its handles to correct it." }));
    }
    const reason = h("textarea", {
      class: "textarea mt-2 hidden text-xs",
      rows: 2,
      maxlength: 500,
      placeholder: "Reason (optional)",
      "aria-label": "Reason for rejecting",
    });
    const error = h("p", { class: "mt-1 hidden text-red-600 dark:text-red-400" });
    const buttons = h("div", { class: "mt-2 flex flex-wrap justify-end gap-1" });
    const close = h("button", { type: "button", class: "btn-ghost btn-sm", text: "Close" });
    close.addEventListener("click", () => this.actions.onClose());
    buttons.append(close);
    if (status === "proposed" || status === "accepted" || status === "edited") {
      const reject = h("button", { type: "button", class: "btn-danger btn-sm", text: "Reject" });
      reject.addEventListener("click", () => {
        if (reason.classList.contains("hidden")) {
          reason.classList.remove("hidden");
          reject.textContent = "Confirm reject";
          reason.focus();
          return;
        }
        this.run(error, () => this.actions.onReject(annotation, reason.value));
      });
      buttons.append(reject);
    }
    // The server's status machine: accept from proposed or rejected only. An
    // edited drawing is already the human's own correction.
    if (status === "proposed" || status === "rejected") {
      const accept = h("button", { type: "button", class: "btn-primary btn-sm", text: "Accept" });
      accept.addEventListener("click", () => this.run(error, () => this.actions.onAccept(annotation)));
      buttons.append(accept);
    }
    this.el.append(reason, error, buttons);
    this.el.classList.remove("hidden");
    this.place(anchor);
  }

  async run(errorEl, fn) {
    if (this.busy) return;
    this.busy = true;
    errorEl.classList.add("hidden");
    try {
      await fn();
    } catch (err) {
      errorEl.textContent = err instanceof Error ? err.message : String(err);
      errorEl.classList.remove("hidden");
    } finally {
      this.busy = false;
    }
  }

  /**
   * Open beside the drawing, never over it: a popover on top of a zone's
   * edge would block the very drag that corrects it. Right of the drawing
   * when there is room, else left of it, else whichever side has more room.
   * @param {{x: number, y: number}[] | null} anchors
   */
  place(anchors) {
    if (!anchors || !anchors.length || this.el.classList.contains("hidden")) return;
    const width = this.el.offsetWidth || 256;
    const height = this.el.offsetHeight || 120;
    const gap = 14;
    const xs = anchors.map((p) => p.x);
    const ys = anchors.map((p) => p.y);
    const left = Math.min(...xs);
    const right = Math.max(...xs);
    const midY = (Math.min(...ys) + Math.max(...ys)) / 2;
    const hostWidth = this.host.clientWidth;
    let x;
    if (right + gap + width <= hostWidth - 8) x = right + gap;
    else if (left - gap - width >= 8) x = left - gap - width;
    else x = hostWidth - right > left ? hostWidth - width - 8 : 8;
    const maxX = Math.max(0, hostWidth - width - 8);
    const maxY = Math.max(0, this.host.clientHeight - height - 8);
    x = Math.min(maxX, Math.max(8, x));
    const y = Math.min(maxY, Math.max(8, midY - height / 2));
    // CSSOM writes are allowed under style-src 'self'; style attributes are not.
    this.el.style.left = `${x}px`;
    this.el.style.top = `${y}px`;
  }

  hide() {
    this.current = null;
    this.el.classList.add("hidden");
  }

  get visible() {
    return !this.el.classList.contains("hidden");
  }

  destroy() {
    this.el.remove();
  }
}
