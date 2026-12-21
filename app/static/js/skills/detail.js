// Skill detail page behaviour (loaded as an ES module by skill_detail.html).
//
// - The version diff: two version pickers and a unified or side-by-side
//   view, computed by diff.js from the JSON in #diff-panel[data-versions]
//   and drawn with DOM calls and textContent only (skill text is model or
//   user text).
// - Actions, one delegated listener on #skill-root so the re-rendered body
//   keeps working: Test (replay), Approve, Reject with a reason, Roll back
//   (after a confirmation dialog), Enable or Disable, and Edit as a new
//   version (tool parameters as JSON; the new version keeps the examples). Each posts to
//   /api/skills/... with the CSRF header, then the detail body is fetched
//   again (GET /skills/partials/detail/{id}) and swapped in by htmx.
// - While a replay is still running on the server the body is refreshed
//   every few seconds until it finishes.

import { requestJson } from "../learning/api.js";
import { toggleSkill } from "./actions.js";
import { parseParams, skillEndpoints } from "./api.js";
import { diffSummary, diffVersions, findVersion, splitRows } from "./diff.js";
import {
  announce,
  clearFieldErrors,
  confirmDialog,
  formFields,
  messageOf,
  setBusy,
  showError,
  showFieldErrors,
  swapFromServer,
} from "./dom.js";

const POLL_MS = 2500;
const POLL_LIMIT = 240; // 10 minutes; after that the user reloads by hand.
const REASON_LIMIT = 1000;

const root = document.getElementById("skill-root");
let polls = 0;
let pollTimer = 0;

function detailEl() {
  return document.getElementById("skill-detail");
}

function skillId() {
  return detailEl()?.dataset.skillId || "";
}

// Diff.

const ROW_CLASS = {
  same: "",
  del: "bg-red-50 text-red-800 dark:bg-red-900/30 dark:text-red-200",
  add: "bg-green-50 text-green-800 dark:bg-green-900/30 dark:text-green-200",
};
const ROW_PREFIX = { same: "  ", del: "- ", add: "+ " };
const ROW_SR = { same: "Unchanged: ", del: "Removed: ", add: "Added: " };

function parseVersions(panel) {
  try {
    const value = JSON.parse(panel.dataset.versions || "[]");
    return Array.isArray(value) ? value : [];
  } catch {
    return [];
  }
}

function srOnly(text) {
  const span = document.createElement("span");
  span.className = "sr-only";
  span.textContent = text;
  return span;
}

/** @param {{op: string, text: string}} row */
function unifiedLine(row) {
  const li = document.createElement("li");
  li.className = `whitespace-pre-wrap px-2 py-0.5 font-mono text-xs ${ROW_CLASS[row.op] || ""}`.trim();
  li.dataset.op = row.op;
  const prefix = document.createElement("span");
  prefix.setAttribute("aria-hidden", "true");
  prefix.textContent = ROW_PREFIX[row.op] || "  ";
  li.append(prefix, srOnly(ROW_SR[row.op] || ""), document.createTextNode(row.text));
  return li;
}

function splitCell(row) {
  const td = document.createElement("td");
  td.className = `whitespace-pre-wrap align-top font-mono text-xs ${row ? ROW_CLASS[row.op] || "" : ""}`.trim();
  if (row) {
    td.dataset.op = row.op;
    if (row.op !== "same") td.append(srOnly(ROW_SR[row.op]));
    td.append(document.createTextNode(row.text));
  }
  return td;
}

function sectionBlock(section, mode, fromLabel, toLabel) {
  const wrap = document.createElement("div");
  wrap.dataset.diffSection = section.key;
  const heading = document.createElement("h3");
  heading.className = "text-xs font-semibold uppercase tracking-wide muted";
  heading.textContent = section.changed ? section.label : `${section.label} (no change)`;
  wrap.append(heading);
  if (!section.changed) return wrap;
  if (mode === "split") {
    const table = document.createElement("table");
    table.className = "table mt-1 w-full table-fixed";
    const caption = document.createElement("caption");
    caption.className = "sr-only";
    caption.textContent = `${section.label}: ${fromLabel} on the left, ${toLabel} on the right`;
    const head = document.createElement("thead");
    const hr = document.createElement("tr");
    for (const label of [fromLabel, toLabel]) {
      const th = document.createElement("th");
      th.scope = "col";
      th.textContent = label;
      hr.append(th);
    }
    head.append(hr);
    const body = document.createElement("tbody");
    for (const pair of splitRows(section.rows)) {
      const tr = document.createElement("tr");
      tr.append(splitCell(pair.left), splitCell(pair.right));
      body.append(tr);
    }
    table.append(caption, head, body);
    wrap.append(table);
  } else {
    const list = document.createElement("ol");
    list.className = "mt-1 rounded border border-slate-200 dark:border-slate-800";
    list.setAttribute("aria-label", `${section.label} changes`);
    for (const row of section.rows) list.append(unifiedLine(row));
    wrap.append(list);
  }
  return wrap;
}

export function renderDiff() {
  const panel = document.getElementById("diff-panel");
  const output = document.getElementById("diff-output");
  if (!panel || !output) return;
  const versions = parseVersions(panel);
  const fromSelect = panel.querySelector("[data-diff-from]");
  const toSelect = panel.querySelector("[data-diff-to]");
  if (!(fromSelect instanceof HTMLSelectElement) || !(toSelect instanceof HTMLSelectElement)) return;
  const checked = panel.querySelector("[data-diff-mode]:checked");
  const mode = checked instanceof HTMLInputElement && checked.value === "split" ? "split" : "unified";
  const from = findVersion(versions, fromSelect.value);
  const to = findVersion(versions, toSelect.value);
  output.replaceChildren();
  if (!from || !to) {
    const p = document.createElement("p");
    p.className = "text-xs muted";
    p.textContent = "Pick two versions to compare.";
    output.append(p);
    return;
  }
  const result = diffVersions(from, to);
  const summary = document.createElement("p");
  summary.className = "text-xs";
  summary.dataset.testid = "diff-summary";
  summary.textContent = diffSummary(result, from.version, to.version);
  output.append(summary);
  if (Number(from.version) === Number(to.version)) return;
  const fromLabel = `v${from.version} (${from.status})`;
  const toLabel = `v${to.version} (${to.status})`;
  for (const section of result.sections) output.append(sectionBlock(section, mode, fromLabel, toLabel));
}

function compareSelection() {
  const panel = document.getElementById("diff-panel");
  const from = panel?.querySelector("[data-diff-from]");
  const to = panel?.querySelector("[data-diff-to]");
  return {
    from: from instanceof HTMLSelectElement ? from.value : undefined,
    to: to instanceof HTMLSelectElement ? to.value : undefined,
  };
}

// Refresh.

/**
 * Re-render the detail body from the server, keeping the compared versions,
 * then focus the version that was acted on.
 * @param {string | null} focusVersion
 */
async function refreshDetail(focusVersion = null) {
  const target = detailEl();
  const id = skillId();
  if (!target || !id) return;
  const { from, to } = compareSelection();
  try {
    await swapFromServer(skillEndpoints.detail(id, from, to), target);
  } catch {
    window.location.reload();
    return;
  }
  syncTitle();
  if (focusVersion) {
    const heading = document.getElementById(`version-${focusVersion}-title`);
    if (heading instanceof HTMLElement) heading.focus();
  }
}

/** Keep the browser tab title in step with the re-rendered heading (approve can rename). */
function syncTitle() {
  const title = detailEl()?.dataset.skillTitle;
  if (title) document.title = `${title} | Skills | Trading Copilot`;
}

function schedulePoll() {
  window.clearTimeout(pollTimer);
  const body = detailEl();
  if (!body || body.dataset.testRunning !== "1" || polls >= POLL_LIMIT) return;
  polls += 1;
  pollTimer = window.setTimeout(() => refreshDetail(null), POLL_MS);
}

// Actions.

/** @param {Element} el */
function versionCard(el) {
  return /** @type {HTMLElement | null} */ (el.closest("[data-version].card"));
}

/**
 * Post one version action, then re-render. Resolves false when the POST failed.
 * @param {HTMLElement} card
 * @param {string} url
 * @param {unknown} body
 * @param {string} done
 * @returns {Promise<boolean>}
 */
async function versionAction(card, url, body, done) {
  const slot = /** @type {HTMLElement | null} */ (card.querySelector("[data-version-error]"));
  showError(slot, "");
  setBusy(card, true);
  try {
    await requestJson(url, { method: "POST", body });
  } catch (err) {
    setBusy(card, false);
    showError(slot, messageOf(err));
    return false;
  }
  announce(done);
  polls = 0;
  await refreshDetail(card.dataset.version || null);
  return true;
}

/** @param {HTMLElement} button */
async function onTest(button) {
  const card = versionCard(button);
  if (!card) return;
  const version = card.dataset.version || "";
  const label = button.textContent;
  button.textContent = "Replay running";
  // On a refused or failed POST (409 busy, 422, network) no replay is
  // running, so the button gets its own label back.
  const ok = await versionAction(card, skillEndpoints.test(skillId(), version), {}, `Replay test of v${version} finished.`);
  if (!ok) button.textContent = label;
}

/** @param {HTMLElement} button */
async function onApprove(button) {
  const card = versionCard(button);
  if (!card) return;
  const version = card.dataset.version || "";
  await versionAction(card, skillEndpoints.approve(skillId(), version), {}, `v${version} approved and current.`);
}

/** @param {HTMLElement} button */
async function onRollback(button) {
  const card = versionCard(button);
  if (!card) return;
  const version = card.dataset.version || "";
  const ok = await confirmDialog({
    title: `Roll back to v${version}?`,
    message: `v${version} becomes the current version again; the Analyst uses it while the skill is enabled. Newer versions are kept and can be made current later.`,
    confirmLabel: `Roll back to v${version}`,
    opener: button,
  });
  if (!ok) return;
  await versionAction(card, skillEndpoints.rollback(skillId()), { version: Number(version) }, `Rolled back to v${version}.`);
}

/** @param {HTMLFormElement} form */
async function onReject(form) {
  const card = versionCard(form);
  if (!card) return;
  const reason = (formFields(form).reason || "").trim();
  if (!reason) {
    showFieldErrors(form, { reason: "Give a reason, so the builder does not propose it again." });
    return;
  }
  if (reason.length > REASON_LIMIT) {
    showFieldErrors(form, { reason: `At most ${REASON_LIMIT} characters.` });
    return;
  }
  clearFieldErrors(form);
  const version = card.dataset.version || "";
  const submitter = form.querySelector("button[type=submit]");
  const ok = await confirmDialog({
    title: `Reject v${version}?`,
    message: `v${version} can no longer be approved or made current, and the builder is told your reason so it does not propose it again.`,
    confirmLabel: `Reject v${version}`,
    opener: submitter instanceof HTMLElement ? submitter : null,
  });
  if (!ok) return;
  await versionAction(card, skillEndpoints.reject(skillId(), version), { reason }, `v${version} rejected.`);
}

/** @param {HTMLFormElement} form */
async function onEdit(form) {
  const card = versionCard(form);
  if (!card) return;
  const fields = formFields(form);
  const parsed = parseParams(fields.tool_params || "");
  if ("error" in parsed) {
    showFieldErrors(form, { tool_params: parsed.error });
    return;
  }
  clearFieldErrors(form);
  const version = Number(card.dataset.version || "0");
  const body = { from_version: version, tool_params: parsed.params };
  const summary = (fields.change_summary || "").trim().slice(0, REASON_LIMIT);
  if (summary) body.change_summary = summary;
  const slot = /** @type {HTMLElement | null} */ (card.querySelector("[data-version-error]"));
  showError(slot, "");
  setBusy(card, true);
  let created = null;
  try {
    created = await requestJson(skillEndpoints.editVersion(skillId()), { method: "POST", body });
  } catch (err) {
    setBusy(card, false);
    showFieldErrors(form, { tool_params: messageOf(err) });
    return;
  }
  const number = created?.version?.version;
  announce(number ? `v${number} drafted. Test it, then approve it to use it.` : "New version drafted.");
  await refreshDetail(number ? String(number) : null);
}

/** @param {HTMLElement} button */
async function onToggle(button) {
  if (await toggleSkill(button)) {
    await refreshDetail(null);
    const again = detailEl()?.querySelector('[data-action="toggle-skill"]');
    if (again instanceof HTMLElement) again.focus();
  }
}

// Wiring.

if (root) {
  root.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-action]") : null;
    if (!(target instanceof HTMLElement) || target.hasAttribute("disabled")) return;
    const action = target.dataset.action;
    if (action === "test") onTest(target);
    else if (action === "approve") onApprove(target);
    else if (action === "rollback") onRollback(target);
    else if (action === "toggle-skill") onToggle(target);
  });

  root.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (form.matches("[data-reject-form]")) {
      event.preventDefault();
      onReject(form);
    } else if (form.matches("[data-edit-form]")) {
      event.preventDefault();
      onEdit(form);
    } else if (form.matches("[data-diff-form]")) {
      event.preventDefault();
      renderDiff();
    }
  });

  root.addEventListener("change", (event) => {
    const target = event.target;
    if (target instanceof Element && target.matches("[data-diff-from], [data-diff-to], [data-diff-mode]")) renderDiff();
  });

  // htmx:load fires on the swapped-in body once htmx processed it.
  document.addEventListener("htmx:load", (event) => {
    const loaded = /** @type {any} */ (event).detail?.elt;
    if (loaded instanceof HTMLElement && loaded.id === "skill-detail") {
      syncTitle();
      renderDiff();
      schedulePoll();
    }
  });

  renderDiff();
  schedulePoll();
}
