// Learning page behaviour (loaded as an ES module by learning.html).
//
// One set of delegated listeners on #learning-root, so cards that htmx swaps
// in later work without re-binding:
// - the ARIA tabs keyboard pattern on the tab strip;
// - proposal actions: Approve, Edit then approve (validated per kind before
//   the request; the server validates again), Reject with a reason;
// - best practices: enable/disable switch and the edit form (a new version);
// - memories: edit, and delete after a confirmation (the shared modal);
// - Undo of an applied preference change, after a confirmation;
// - the "Reflect on recent learnings" button (reflect.js);
// - "Turn into skill draft" on skill draft proposals (Phase 8): the server
//   creates the skill draft, then the card is re-rendered with a link to it.
// After each action the affected card is re-rendered by the server. Buttons
// and forms carry the same data-*-id as their card, so lookups name the card
// (.card[...]); otherwise the fresh card would replace the button itself.

import { ApiError, endpoints, requestJson } from "./api.js";
import {
  announce,
  clearFieldErrors,
  confirmDialog,
  formFields,
  setBusy,
  showError,
  showFieldErrors,
  swapFromServer,
} from "./dom.js";
import { parseScope, validateBestPractice, validateEdit, validateMemoryFields, validateReason } from "./helpers.js";
import { startReflection, stopReflection } from "./reflect.js";

const root = document.getElementById("learning-root");

/** @param {unknown} err */
function messageOf(err) {
  if (err instanceof ApiError) return err.message;
  return "Something went wrong. Check your connection and try again.";
}

/** @param {HTMLElement} el */
function parseContent(el) {
  try {
    const value = JSON.parse(el.dataset.content || "{}");
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

function adjustPendingCount(delta) {
  const badge = document.querySelector('[data-testid="learning-tab-count-proposals"]');
  if (!badge) return;
  const next = Math.max(0, (parseInt(badge.textContent || "0", 10) || 0) + delta);
  if (next === 0) badge.remove();
  else badge.textContent = String(next);
}

// Tabs.

function tabs() {
  return /** @type {HTMLElement[]} */ ([...document.querySelectorAll('[role="tab"][data-learning-tab]')]);
}

/** @param {KeyboardEvent} event */
function onTabKey(event) {
  const current = /** @type {HTMLElement} */ (event.target);
  if (!current.matches('[role="tab"]')) return;
  const list = tabs();
  const index = list.indexOf(current);
  let next = -1;
  if (event.key === "ArrowRight") next = (index + 1) % list.length;
  else if (event.key === "ArrowLeft") next = (index - 1 + list.length) % list.length;
  else if (event.key === "Home") next = 0;
  else if (event.key === "End") next = list.length - 1;
  else if (event.key === " ") {
    event.preventDefault();
    current.click();
    return;
  }
  if (next < 0) return;
  event.preventDefault();
  for (const tab of list) tab.tabIndex = -1;
  list[next].tabIndex = 0;
  list[next].focus();
}

let refocusTab = false;
document.addEventListener("htmx:beforeRequest", (event) => {
  const source = /** @type {any} */ (event).detail?.elt;
  if (source instanceof HTMLElement && source.matches("[data-learning-tab]")) refocusTab = true;
});
// htmx:load fires on the new content once htmx has processed it (the old
// #learning-tabs is detached by the outerHTML swap, so its own events never
// reach the document). data-ready marks a tab strip whose links htmx now
// handles; the browser tests wait for it.
document.addEventListener("htmx:load", (event) => {
  const loaded = /** @type {any} */ (event).detail?.elt;
  if (!(loaded instanceof HTMLElement)) return;
  const strip = loaded.id === "learning-tabs" ? loaded : loaded.querySelector("#learning-tabs");
  if (!(strip instanceof HTMLElement)) return;
  strip.dataset.ready = "1";
  if (!refocusTab || strip !== loaded) return;
  refocusTab = false;
  const selected = strip.querySelector('[role="tab"][aria-selected="true"]');
  if (selected instanceof HTMLElement) selected.focus();
});

// Proposals.

/** @param {Element} card */
function proposalError(card) {
  return /** @type {HTMLElement | null} */ (card.querySelector("[data-proposal-error]"));
}

/**
 * Run one proposal action, then re-render its card.
 * @param {HTMLElement} card
 * @param {string} url
 * @param {unknown} body
 * @param {string} done
 */
async function proposalAction(card, url, body, done, pendingDelta = -1) {
  const id = card.dataset.proposalId || "";
  showError(proposalError(card), "");
  setBusy(card, true);
  try {
    await requestJson(url, { method: "POST", body });
  } catch (err) {
    setBusy(card, false);
    showError(proposalError(card), messageOf(err));
    return false;
  }
  if (pendingDelta) adjustPendingCount(pendingDelta);
  announce(done);
  await swapFromServer(endpoints.proposalCard(id), card).catch(() => window.location.reload());
  return true;
}

/** @param {HTMLFormElement} form */
async function submitEdit(form) {
  const card = /** @type {HTMLElement | null} */ (form.closest(".card[data-proposal-id]"));
  if (!card) return;
  const kind = form.dataset.kind || "";
  // Each preference input names its field type, so 4.0 is still a float.
  const types = /** @type {Record<string, string>} */ ({});
  for (const input of form.querySelectorAll("input[data-type][name^='pref:']")) {
    if (input instanceof HTMLInputElement) types[input.name.slice(5)] = input.dataset.type || "";
  }
  const result = validateEdit(kind, formFields(form), parseContent(form), types);
  if (!result.ok) {
    showFieldErrors(form, result.errors);
    return;
  }
  clearFieldErrors(form);
  await proposalAction(card, endpoints.editApprove(card.dataset.proposalId), result.body, "Edited and approved.");
}

/** @param {HTMLFormElement} form */
async function submitReject(form) {
  const card = /** @type {HTMLElement | null} */ (form.closest(".card[data-proposal-id]"));
  if (!card) return;
  const result = validateReason(formFields(form).reason);
  if (!result.ok) {
    showFieldErrors(form, { reason: result.error });
    return;
  }
  clearFieldErrors(form);
  await proposalAction(card, endpoints.reject(card.dataset.proposalId), { reason: result.reason }, "Proposal rejected.");
}

// Best practices.

/** @param {HTMLElement} button */
async function toggleBestPractice(button) {
  const card = /** @type {HTMLElement | null} */ (button.closest(".card[data-best-practice-id]"));
  if (!card) return;
  const id = card.dataset.bestPracticeId || "";
  const enable = button.dataset.enabled !== "1";
  if (!enable) {
    // Disabling changes what the Analyst follows from the next answer, so it
    // asks first, as disabling a skill does; enabling needs no warning.
    const ok = await confirmDialog({
      title: "Disable this best practice?",
      message: "The Analyst stops applying and citing it from the next answer. Its versions are kept and you can enable it again.",
      confirmLabel: "Disable best practice",
      opener: button,
    });
    if (!ok) return;
  }
  const slot = /** @type {HTMLElement | null} */ (card.querySelector("[data-bp-error]"));
  showError(slot, "");
  setBusy(card, true);
  try {
    await requestJson(endpoints.bestPracticeToggle(id, enable), { method: "POST", body: {} });
  } catch (err) {
    setBusy(card, false);
    showError(slot, messageOf(err));
    return;
  }
  announce(enable ? "Best practice enabled." : "Best practice disabled.");
  await swapFromServer(`/learning/partials/best-practices/${encodeURIComponent(id)}`, card).catch(() =>
    window.location.reload(),
  );
  const fresh = document.getElementById(`bp-${id}`);
  const again = fresh?.querySelector('[data-action="toggle-best-practice"]');
  if (again instanceof HTMLElement) again.focus();
}

/** @param {HTMLFormElement} form */
async function submitBestPractice(form) {
  const card = /** @type {HTMLElement | null} */ (form.closest(".card[data-best-practice-id]"));
  if (!card) return;
  const result = validateBestPractice(formFields(form));
  if (!result.ok) {
    showFieldErrors(form, result.errors);
    return;
  }
  clearFieldErrors(form);
  const id = card.dataset.bestPracticeId || "";
  setBusy(card, true);
  try {
    await requestJson(endpoints.bestPractice(id), { method: "PATCH", body: result.body });
  } catch (err) {
    setBusy(card, false);
    showFieldErrors(form, { form: messageOf(err) });
    return;
  }
  announce("Saved as a new version.");
  await swapFromServer(`/learning/partials/best-practices/${encodeURIComponent(id)}`, card).catch(() =>
    window.location.reload(),
  );
}

// Memories.

/** @param {HTMLFormElement} form */
async function submitMemory(form) {
  const item = /** @type {HTMLElement | null} */ (form.closest(".card[data-memory-id]"));
  if (!item) return;
  const fields = formFields(form);
  const result = validateMemoryFields(fields);
  const scoped = parseScope(fields);
  const errors = { ...result.errors, ...(scoped ? scoped.errors : {}) };
  if (Object.keys(errors).length) {
    showFieldErrors(form, errors);
    return;
  }
  clearFieldErrors(form);
  const id = item.dataset.memoryId || "";
  setBusy(item, true);
  try {
    await requestJson(endpoints.memory(id), {
      method: "PATCH",
      body: scoped
        ? { memory: result.memory, topics: result.topics, scope: scoped.scope }
        : { memory: result.memory, topics: result.topics },
    });
  } catch (err) {
    setBusy(item, false);
    showFieldErrors(form, { form: messageOf(err) });
    return;
  }
  announce("Memory saved.");
  await swapFromServer(`/learning/partials/memories/${encodeURIComponent(id)}`, item).catch(() =>
    window.location.reload(),
  );
}

/** @param {HTMLElement} button */
async function deleteMemory(button) {
  const item = /** @type {HTMLElement | null} */ (button.closest(".card[data-memory-id]"));
  if (!item) return;
  const text = item.querySelector("[data-memory-text]")?.textContent?.trim() || "";
  const ok = await confirmDialog({
    title: "Delete this memory?",
    message: `"${text.slice(0, 200)}" will no longer be given to the Analyst. This cannot be undone.`,
    confirmLabel: "Delete memory",
    opener: button,
  });
  if (!ok) return;
  const slot = /** @type {HTMLElement | null} */ (item.querySelector("[data-memory-error]"));
  setBusy(item, true);
  try {
    await requestJson(endpoints.memory(item.dataset.memoryId), { method: "DELETE" });
  } catch (err) {
    setBusy(item, false);
    showError(slot, messageOf(err));
    return;
  }
  const next = item.nextElementSibling || item.previousElementSibling;
  item.remove();
  announce("Memory deleted.");
  const focusTarget = next?.querySelector("button, summary");
  if (focusTarget instanceof HTMLElement) focusTarget.focus();
}

/**
 * Undo an applied preference change, after a confirmation: the saved
 * analysis preference goes back to its previous value at once, for every
 * later analysis.
 * @param {HTMLElement} button
 */
async function undoPreference(button) {
  const card = /** @type {HTMLElement | null} */ (button.closest(".card[data-proposal-id]"));
  if (!card) return;
  const ok = await confirmDialog({
    title: "Undo this preference change?",
    message: "The saved analysis preference goes back to its previous value, and the next analyses use that value.",
    confirmLabel: "Undo change",
    opener: button,
  });
  if (!ok) return;
  proposalAction(card, endpoints.undo(card.dataset.proposalId), {}, "Preference change undone.", 0);
}

// Skill drafts (Phase 8).

/**
 * Turn a skill draft proposal into a skill draft, then re-render its card,
 * which then links to the new skill. A pending proposal counts as kept.
 * @param {HTMLElement} button
 */
async function turnIntoSkill(button) {
  const card = /** @type {HTMLElement | null} */ (button.closest(".card[data-proposal-id]"));
  if (!card) return;
  const id = card.dataset.proposalId || "";
  const wasPending = card.dataset.status === "pending";
  const slot = /** @type {HTMLElement | null} */ (card.querySelector("[data-to-skill-error]"));
  showError(slot, "");
  setBusy(card, true);
  try {
    await requestJson(endpoints.toSkill(id), { method: "POST", body: {} });
  } catch (err) {
    setBusy(card, false);
    showError(slot, messageOf(err));
    return;
  }
  if (wasPending) adjustPendingCount(-1);
  announce("Skill draft created. Open it on the Skills page to test and approve it.");
  await swapFromServer(endpoints.proposalCard(id), card).catch(() => window.location.reload());
  const fresh = document.getElementById(`proposal-${id}`);
  const link = fresh?.querySelector("[data-skill-link]");
  if (link instanceof HTMLElement) link.focus();
}

// Wiring.

if (root) {
  root.addEventListener("keydown", onTabKey);

  root.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-action]") : null;
    if (!(target instanceof HTMLElement) || target.hasAttribute("disabled")) return;
    const action = target.dataset.action;
    if (action === "approve") {
      const card = /** @type {HTMLElement | null} */ (target.closest(".card[data-proposal-id]"));
      if (card) {
        const kept = card.dataset.kind === "skill_draft";
        proposalAction(card, endpoints.approve(card.dataset.proposalId), {}, kept ? "Skill draft kept." : "Proposal approved.");
      }
    } else if (action === "undo-preference") {
      undoPreference(target);
    } else if (action === "toggle-best-practice") {
      toggleBestPractice(target);
    } else if (action === "delete-memory") {
      deleteMemory(target);
    } else if (action === "to-skill") {
      turnIntoSkill(target);
    } else if (action === "reflect") {
      startReflection();
    } else if (action === "reflect-stop") {
      stopReflection();
    }
  });

  root.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (form.matches("[data-edit-form]")) {
      event.preventDefault();
      submitEdit(form);
    } else if (form.matches("[data-reject-form]")) {
      event.preventDefault();
      submitReject(form);
    } else if (form.matches("[data-bp-edit-form]")) {
      event.preventDefault();
      submitBestPractice(form);
    } else if (form.matches("[data-memory-edit-form]")) {
      event.preventDefault();
      submitMemory(form);
    }
  });
}
