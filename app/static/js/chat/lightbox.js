// Click-to-zoom for attachment thumbnails, in the chat and on the Lessons pages.
//
// Any element with data-lightbox="<image url>" opens the image in a modal
// <dialog>; data-lightbox-caption is shown under it and elements sharing a
// data-lightbox-group can be stepped through with the arrow keys or the
// Previous and Next buttons. The dialog is built once with DOM calls (no
// markup strings, no inline styles: CSP style-src 'self'); its look comes
// from the chat-lightbox* classes in tailwind/input.css.
//
// Accessibility: showModal() makes the page behind inert and puts focus in
// the dialog, Escape closes it (the dialog's own cancel), focus returns to
// the thumbnail that opened it, and the image has the caption as alt text.
//
// Only same-origin paths under /attachments/ are opened, so an element
// whose attribute was tampered with cannot load an image from elsewhere.
// The module starts itself on import (one delegated click listener) and
// exports the pure helpers for the node tests.

/** True for a URL the lightbox may open: a same-origin /attachments/ path. */
export function isAllowedImageUrl(url) {
  return /^\/attachments\/[A-Za-z0-9._~%-]+\/(original|thumb|llm)$/.test(String(url || ""));
}

/**
 * The index to show after stepping `delta` from `index` in a list of `length`
 * (wraps around).
 */
export function stepIndex(index, delta, length) {
  if (length <= 0) return -1;
  return (((index + delta) % length) + length) % length;
}

/** @param {Element} el */
function itemOf(el) {
  const h = /** @type {HTMLElement} */ (el);
  return { url: h.dataset.lightbox || "", caption: h.dataset.lightboxCaption || "" };
}

class Lightbox {
  constructor() {
    this.dialog = /** @type {HTMLDialogElement | null} */ (null);
    this.items = /** @type {{url: string, caption: string}[]} */ ([]);
    this.index = 0;
    this.opener = /** @type {HTMLElement | null} */ (null);
  }

  build() {
    if (this.dialog) return this.dialog;
    const dialog = document.createElement("dialog");
    dialog.className = "chat-lightbox";
    dialog.setAttribute("aria-label", "Image viewer");
    const figure = document.createElement("figure");
    figure.className = "chat-lightbox-figure";
    const img = document.createElement("img");
    img.className = "chat-lightbox-img";
    img.alt = "";
    img.dataset.slot = "img";
    const caption = document.createElement("figcaption");
    caption.className = "chat-lightbox-caption";
    caption.dataset.slot = "caption";
    figure.append(img, caption);
    const bar = document.createElement("div");
    bar.className = "chat-lightbox-bar";
    const button = (label, action) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn-secondary btn-sm";
      b.textContent = label;
      b.dataset.action = action;
      return b;
    };
    const counter = document.createElement("span");
    counter.className = "chat-lightbox-count";
    counter.dataset.slot = "count";
    const open = document.createElement("a");
    open.className = "btn-ghost btn-sm";
    open.textContent = "Open original";
    open.target = "_blank";
    open.rel = "noopener";
    open.dataset.slot = "open";
    bar.append(button("Previous", "prev"), counter, button("Next", "next"), open, button("Close", "close"));
    dialog.append(figure, bar);
    dialog.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (target === dialog) {
        // A click on the backdrop (outside the content box) closes.
        dialog.close();
        return;
      }
      const action = target ? target.closest("[data-action]") : null;
      if (!action) return;
      const name = action.getAttribute("data-action");
      if (name === "close") dialog.close();
      else if (name === "prev") this.step(-1);
      else if (name === "next") this.step(1);
    });
    dialog.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        this.step(-1);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        this.step(1);
      }
    });
    dialog.addEventListener("close", () => {
      const img2 = /** @type {HTMLImageElement} */ (dialog.querySelector('[data-slot="img"]'));
      img2.removeAttribute("src");
      const back = this.opener;
      this.opener = null;
      if (back && back.isConnected) back.focus();
    });
    document.body.append(dialog);
    this.dialog = dialog;
    return dialog;
  }

  /** @param {HTMLElement} trigger */
  open(trigger) {
    const group = trigger.dataset.lightboxGroup || "";
    const scope = trigger.closest("[data-lightbox-scope]") || document;
    const members = group
      ? Array.from(scope.querySelectorAll("[data-lightbox]")).filter((el) => /** @type {HTMLElement} */ (el).dataset.lightboxGroup === group && !(/** @type {HTMLElement} */ (el).hidden))
      : [trigger];
    const list = members.map(itemOf).filter((i) => isAllowedImageUrl(i.url));
    const index = members.indexOf(trigger);
    if (!list.length || index < 0 || !isAllowedImageUrl(itemOf(trigger).url)) return;
    this.items = list;
    this.index = Math.min(index, list.length - 1);
    this.opener = trigger;
    const dialog = this.build();
    this.show();
    if (!dialog.open) dialog.showModal();
    /** @type {HTMLElement | null} */ (dialog.querySelector('[data-action="close"]'))?.focus();
  }

  step(delta) {
    if (this.items.length < 2) return;
    this.index = stepIndex(this.index, delta, this.items.length);
    this.show();
  }

  show() {
    const dialog = this.dialog;
    if (!dialog) return;
    const item = this.items[this.index];
    const img = /** @type {HTMLImageElement} */ (dialog.querySelector('[data-slot="img"]'));
    img.src = item.url;
    img.alt = item.caption || "Attached image";
    dialog.querySelector('[data-slot="caption"]').textContent = item.caption;
    const many = this.items.length > 1;
    dialog.querySelector('[data-slot="count"]').textContent = many ? `${this.index + 1} of ${this.items.length}` : "";
    for (const name of ["prev", "next"]) {
      const b = /** @type {HTMLElement} */ (dialog.querySelector(`[data-action="${name}"]`));
      b.hidden = !many;
    }
    /** @type {HTMLAnchorElement} */ (dialog.querySelector('[data-slot="open"]')).href = item.url;
  }
}

/** Start the delegated listener (idempotent). */
export function startLightbox(doc = document) {
  const flag = "copilotLightbox";
  if (doc.body.dataset[flag] === "1") return;
  doc.body.dataset[flag] = "1";
  const box = new Lightbox();
  doc.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-lightbox]") : null;
    if (!target) return;
    event.preventDefault();
    box.open(/** @type {HTMLElement} */ (target));
  });
}

if (typeof document !== "undefined" && document.body) startLightbox(document);
