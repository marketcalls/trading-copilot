// The app's one confirmation modal, used instead of the browser's native
// dialogs (which the app never calls: tests/unit/test_no_native_dialogs.py).
//
// Markup: templates/partials/_modal.html (a <dialog id="app-modal">, included
// by base.html). If a page lacks it, the same markup is built with DOM calls.
//
// API (see the README, "Confirmation modal"):
//
// 1. openConfirm({title, body, confirmLabel, cancelLabel, danger, opener})
//    returns a Promise<boolean>: true only when the user picks Confirm. Esc,
//    Cancel and a click on the backdrop resolve false. Focus starts on
//    Cancel (the safe choice), stays inside the dialog while it is open, and
//    returns to `opener` (default: the element focused before) afterwards.
//    ES modules import it from "/static/js/modal.js"; classic scripts use
//    window.copilotModal.openConfirm.
// 2. hx-confirm="Question?" on any htmx element: the htmx:confirm event is
//    intercepted, the question appears in the modal and the request is
//    issued (evt.detail.issueRequest(true)) only after Confirm. Optional
//    attributes on the same element: data-confirm-title, data-confirm-label,
//    data-confirm-cancel, data-confirm-danger="false" (a non-destructive
//    confirmation gets the primary button style).
// 3. data-confirm="Question?" on a plain <form> (no htmx) or an <a href>:
//    the submit or navigation waits for Confirm. Same optional attributes.
//
// All text is set with textContent, never as HTML.

const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
const MAX_TEXT = 600;

export const DEFAULTS = Object.freeze({
  title: "Are you sure?",
  confirmLabel: "Confirm",
  cancelLabel: "Cancel",
});

/** @param {unknown} value @param {string} fallback */
function text(value, fallback) {
  const s = typeof value === "string" ? value.trim() : "";
  if (!s) return fallback;
  return s.length > MAX_TEXT ? `${s.slice(0, MAX_TEXT - 3)}...` : s;
}

/**
 * Normalised modal options (defaults filled in, texts trimmed and capped).
 * @param {{title?: string, body?: string, confirmLabel?: string, cancelLabel?: string, danger?: boolean, opener?: any}} [options]
 */
export function normaliseOptions(options = {}) {
  return {
    title: text(options.title, DEFAULTS.title),
    body: text(options.body, ""),
    confirmLabel: text(options.confirmLabel, DEFAULTS.confirmLabel),
    cancelLabel: text(options.cancelLabel, DEFAULTS.cancelLabel),
    danger: options.danger !== false,
    opener: options.opener ?? null,
  };
}

/**
 * Modal options from an element's data-confirm-* attributes.
 * A one-sentence question becomes the title; a longer one ("Delete it? The
 * messages stay.") is split into a title (the question) and a body.
 * @param {{getAttribute?: (name: string) => string | null} | null | undefined} source
 * @param {string} question
 */
export function confirmOptionsFrom(source, question) {
  const attr = (name) => (source && typeof source.getAttribute === "function" ? source.getAttribute(name) : null);
  const q = text(question, "");
  let title = attr("data-confirm-title");
  let body = q;
  if (!title) {
    const mark = q.indexOf("?");
    if (mark > 0 && mark < q.length - 1) {
      title = q.slice(0, mark + 1);
      body = q.slice(mark + 1).trim();
    } else {
      title = q || DEFAULTS.title;
      body = "";
    }
  }
  return normaliseOptions({
    title,
    body,
    confirmLabel: attr("data-confirm-label") || DEFAULTS.confirmLabel,
    cancelLabel: attr("data-confirm-cancel") || DEFAULTS.cancelLabel,
    danger: attr("data-confirm-danger") !== "false",
  });
}

/**
 * The controller of one <dialog>. Works on anything DOM-shaped, so the node
 * tests drive it with a small fake.
 * @param {any} dialog
 * @param {{doc: any}} env
 */
export function createConfirmModal(dialog, env) {
  const doc = env.doc;
  const part = (name) => dialog.querySelector(`[data-modal-${name}]`);
  const title = part("title");
  const body = part("body");
  const confirm = part("confirm");
  const cancel = part("cancel");
  /** @type {null | {resolve: (v: boolean) => void, opener: any}} */
  let pending = null;

  function settle(answer) {
    if (!pending) return;
    const { resolve, opener } = pending;
    pending = null;
    if (dialog.open) dialog.close();
    // Focus goes back where it was, so keyboard users keep their place.
    if (opener && typeof opener.focus === "function" && opener.isConnected !== false) opener.focus();
    resolve(answer);
  }

  confirm.addEventListener("click", () => settle(true));
  cancel.addEventListener("click", () => settle(false));
  // Esc: the browser fires "cancel" first; we close it ourselves so the
  // answer is always settled here.
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    settle(false);
  });
  // A click on the backdrop lands on the dialog element itself.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) settle(false);
  });
  // Closed some other way (form method=dialog, another script): never hang.
  // The event is queued, so it can arrive after the dialog was opened again
  // for the next question; that one must not be cancelled by it.
  dialog.addEventListener("close", () => {
    if (!dialog.open) settle(false);
  });
  dialog.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const items = [...dialog.querySelectorAll(FOCUSABLE)];
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && doc.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && doc.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  /** @param {Parameters<typeof normaliseOptions>[0]} options */
  function open(options) {
    // A second request replaces the first, which counts as cancelled.
    settle(false);
    const o = normaliseOptions(options);
    title.textContent = o.title;
    body.textContent = o.body;
    if (typeof body.toggleAttribute === "function") body.toggleAttribute("hidden", !o.body);
    confirm.textContent = o.confirmLabel;
    cancel.textContent = o.cancelLabel;
    confirm.classList.toggle("btn-danger", o.danger);
    confirm.classList.toggle("btn-primary", !o.danger);
    const opener = o.opener || doc.activeElement || null;
    return new Promise((resolve) => {
      pending = { resolve, opener };
      dialog.showModal();
      cancel.focus();
    });
  }

  return {
    open,
    isOpen: () => pending !== null,
  };
}

/**
 * The htmx:confirm listener. Without an hx-confirm question the request goes
 * on untouched; with one, it waits for the modal.
 * @param {any} event
 * @param {(options: any) => Promise<boolean>} ask
 * @returns {boolean} true when the event was taken over
 */
export function handleHtmxConfirm(event, ask) {
  const detail = event && event.detail ? event.detail : {};
  const question = detail.question;
  if (typeof question !== "string" || !question.trim()) return false;
  event.preventDefault();
  const options = confirmOptionsFrom(detail.elt, question);
  ask(options).then((ok) => {
    if (ok && typeof detail.issueRequest === "function") detail.issueRequest(true);
  });
  return true;
}

/**
 * data-confirm on plain forms and links (no htmx).
 * @param {any} doc
 * @param {(options: any) => Promise<boolean>} ask
 */
export function installDataConfirm(doc, ask) {
  const confirmed = new WeakSet();
  doc.addEventListener(
    "submit",
    (event) => {
      const form = event.target;
      if (!form || typeof form.getAttribute !== "function") return;
      const question = form.getAttribute("data-confirm");
      if (!question || form.hasAttribute("hx-post") || form.hasAttribute("hx-confirm")) return;
      if (confirmed.has(form)) {
        confirmed.delete(form);
        return;
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      const submitter = event.submitter || null;
      ask({ ...confirmOptionsFrom(form, question), opener: submitter }).then((ok) => {
        if (!ok) return;
        confirmed.add(form);
        if (typeof form.requestSubmit === "function") form.requestSubmit(submitter || undefined);
        else form.submit();
      });
    },
    true,
  );
  doc.addEventListener(
    "click",
    (event) => {
      const link = event.target && typeof event.target.closest === "function" ? event.target.closest("a[data-confirm][href]") : null;
      if (!link) return;
      event.preventDefault();
      const href = link.getAttribute("href");
      ask({ ...confirmOptionsFrom(link, link.getAttribute("data-confirm")), opener: link }).then((ok) => {
        if (ok && href) doc.defaultView.location.assign(href);
      });
    },
    true,
  );
}

/** Build the modal markup (the same as partials/_modal.html) when a page lacks it. */
function buildDialog(doc) {
  const dialog = doc.createElement("dialog");
  dialog.id = "app-modal";
  dialog.className = "modal";
  dialog.setAttribute("aria-labelledby", "app-modal-title");
  dialog.setAttribute("aria-describedby", "app-modal-body");
  dialog.setAttribute("data-testid", "app-modal");
  const box = doc.createElement("div");
  box.className = "modal-box";
  const title = doc.createElement("h2");
  title.id = "app-modal-title";
  title.className = "modal-title";
  title.setAttribute("data-modal-title", "");
  const body = doc.createElement("p");
  body.id = "app-modal-body";
  body.className = "modal-body";
  body.setAttribute("data-modal-body", "");
  const row = doc.createElement("div");
  row.className = "modal-actions";
  const cancel = doc.createElement("button");
  cancel.type = "button";
  cancel.className = "btn-secondary btn-sm";
  cancel.setAttribute("data-modal-cancel", "");
  cancel.setAttribute("data-testid", "app-modal-cancel");
  const confirm = doc.createElement("button");
  confirm.type = "button";
  confirm.className = "btn-danger btn-sm";
  confirm.setAttribute("data-modal-confirm", "");
  confirm.setAttribute("data-testid", "app-modal-confirm");
  row.append(cancel, confirm);
  box.append(title, body, row);
  dialog.append(box);
  doc.body.append(dialog);
  return dialog;
}

/** @type {null | {openConfirm: (options: any) => Promise<boolean>}} */
let api = null;

/** Wire the modal into the page once (idempotent). */
export function install(win) {
  if (api) return api;
  const doc = win.document;
  const dialog = doc.getElementById("app-modal") || buildDialog(doc);
  const modal = createConfirmModal(dialog, { doc });
  api = Object.freeze({ openConfirm: (options) => modal.open(options) });
  win.copilotModal = api;
  doc.addEventListener("htmx:confirm", (event) => handleHtmxConfirm(event, api.openConfirm));
  installDataConfirm(doc, api.openConfirm);
  return api;
}

/**
 * Ask before an action. Resolves true only after Confirm.
 * @param {Parameters<typeof normaliseOptions>[0]} options
 * @returns {Promise<boolean>}
 */
export function openConfirm(options) {
  if (typeof window === "undefined" || typeof document === "undefined") return Promise.resolve(false);
  return install(window).openConfirm(options);
}

if (typeof window !== "undefined" && typeof document !== "undefined") {
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => install(window));
  else install(window);
}
