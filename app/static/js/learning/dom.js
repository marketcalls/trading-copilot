// DOM helpers of the Learning page: form values, field errors, the status
// line, the confirmation modal (shared, static/js/modal.js), and re-rendering
// one card from the server.
//
// Model and user text is never put into the page as HTML from here: errors
// and status use textContent, and cards are re-rendered by the server
// (Jinja autoescape) and swapped in by htmx.

import { openConfirm } from "../modal.js";

/** @param {HTMLFormElement} form */
export function formFields(form) {
  /** @type {Record<string, string>} */
  const out = {};
  for (const [name, value] of new FormData(form).entries()) {
    if (typeof value === "string") out[name] = value;
  }
  return out;
}

/**
 * Show per-field errors under their inputs ([data-error-for="name"]); a
 * key with no matching element goes to the form-wide slot.
 * @param {HTMLFormElement} form
 * @param {Record<string, string>} errors
 */
export function showFieldErrors(form, errors) {
  clearFieldErrors(form);
  let first = /** @type {HTMLElement | null} */ (null);
  for (const [name, message] of Object.entries(errors)) {
    const slot = findBy(form, "data-error-for", name) || findBy(form, "data-error-for", "form");
    if (slot) slot.textContent = message;
    const input = form.elements.namedItem(name);
    if (input instanceof HTMLElement) {
      input.setAttribute("aria-invalid", "true");
      if (!first) first = input;
    }
  }
  if (first) first.focus();
}

/** @param {HTMLFormElement} form */
export function clearFieldErrors(form) {
  for (const slot of form.querySelectorAll("[data-error-for]")) slot.textContent = "";
  for (const input of form.querySelectorAll("[aria-invalid]")) input.removeAttribute("aria-invalid");
}

/**
 * The element whose `attr` equals `value` exactly (no selector string is built
 * from the value, so a field name with quotes cannot break the query).
 * @param {ParentNode} root
 * @param {string} attr
 * @param {string} value
 */
export function findBy(root, attr, value) {
  for (const el of root.querySelectorAll(`[${attr}]`)) {
    if (el.getAttribute(attr) === value) return /** @type {HTMLElement} */ (el);
  }
  return null;
}

/**
 * Put a message in an error slot (or hide it when empty).
 * @param {HTMLElement | null} slot
 * @param {string} message
 */
export function showError(slot, message) {
  if (!slot) return;
  slot.textContent = message;
  slot.classList.toggle("hidden", !message);
}

/** Announce a short message in the page's polite live region. */
export function announce(message) {
  const region = document.getElementById("learning-status");
  if (!region) return;
  // Clearing first makes screen readers repeat an identical message.
  region.textContent = "";
  window.setTimeout(() => {
    region.textContent = message;
  }, 30);
}

/**
 * Disable the buttons of a card while a request runs.
 * @param {Element} root
 * @param {boolean} busy
 */
export function setBusy(root, busy) {
  for (const button of root.querySelectorAll("button")) {
    if (busy) {
      if (!button.disabled) button.dataset.busyDisabled = "1";
      button.disabled = true;
    } else if (button.dataset.busyDisabled) {
      delete button.dataset.busyDisabled;
      button.disabled = false;
    }
  }
  if (busy) root.setAttribute("aria-busy", "true");
  else root.removeAttribute("aria-busy");
}

/**
 * Replace `target` with the server's fresh rendering of it. htmx processes
 * the new markup (lazy version lists and the like); without htmx the page
 * reloads, which shows the same state.
 * @param {string} url
 * @param {Element} target
 * @param {"outerHTML" | "beforeend"} [swap]
 */
export async function swapFromServer(url, target, swap = "outerHTML") {
  const htmx = /** @type {any} */ (window).htmx;
  if (!htmx || typeof htmx.ajax !== "function") {
    window.location.reload();
    return;
  }
  // The target is also the source: without one htmx ties every request to
  // document.body, and requests from one element are queued keeping only the
  // last, so proposal cards that arrive close together would be dropped.
  await htmx.ajax("GET", url, { source: target, target, swap });
}

/**
 * Ask before a destructive action, in the app's shared confirmation modal
 * (static/js/modal.js). Resolves true only when the user picks the confirm
 * button; Escape, Cancel and a click outside all resolve false. Focus starts
 * on Cancel and returns to `opener` afterwards.
 *
 * @param {{title: string, message: string, confirmLabel: string, opener?: HTMLElement | null, danger?: boolean}} options
 * @returns {Promise<boolean>}
 */
export function confirmDialog(options) {
  return openConfirm({
    title: options.title,
    body: options.message,
    confirmLabel: options.confirmLabel,
    danger: options.danger !== false,
    opener: options.opener ?? null,
  });
}
