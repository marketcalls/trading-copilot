// DOM helpers of the Skills pages. Form values, field errors, busy states,
// the confirmation dialog and server re-rendering are the Learning page's
// (re-exported here); only the live region differs.
//
// Model and user text is never put into the page as HTML from here.

import { ApiError } from "../learning/api.js";

export {
  clearFieldErrors,
  confirmDialog,
  formFields,
  setBusy,
  showError,
  showFieldErrors,
  swapFromServer,
} from "../learning/dom.js";

/** Announce a short message in the Skills pages' polite live region. */
export function announce(message) {
  const region = document.getElementById("skills-status");
  if (!region) return;
  // Clearing first makes screen readers repeat an identical message.
  region.textContent = "";
  window.setTimeout(() => {
    region.textContent = message;
  }, 30);
}

/** The message of a failed call, for the page. */
export function messageOf(err) {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error && err.name === "StreamError") return err.message;
  return "Something went wrong. Check your connection and try again.";
}
