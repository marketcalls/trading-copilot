// Skills library behaviour (loaded as an ES module by skills.html).
//
// One set of delegated listeners on #skills-root, so cards that htmx swaps
// in later (builder drafts, re-rendered cards) work without re-binding:
// - the enable switch on each card (POST /api/skills/{id}/enable|disable,
//   then the card is re-rendered by the server);
// - the build button and Stop (builder.js);
// - the import form: a zip checked in the browser first (type and size),
//   then POST /api/skills/import as multipart with the CSRF header; on
//   success the new draft's page opens.

import { ApiError, csrfToken, errorMessage } from "../learning/api.js";
import { importFileError, skillEndpoints, skillIdFrom } from "./api.js";
import { toggleSkill } from "./actions.js";
import { startBuild, stopBuild } from "./builder.js";
import { announce, clearFieldErrors, confirmDialog, messageOf, setBusy, showFieldErrors, swapFromServer } from "./dom.js";

const root = document.getElementById("skills-root");

async function toggleCard(button) {
  const id = button.dataset.skillId || "";
  const card = button.closest(".card[data-skill-id]");
  if (!(await toggleSkill(button)) || !card) return;
  await swapFromServer(skillEndpoints.card(id), card).catch(() => window.location.reload());
  for (const fresh of document.querySelectorAll(".card[data-skill-id]")) {
    if (!(fresh instanceof HTMLElement) || fresh.dataset.skillId !== id) continue;
    const again = fresh.querySelector('[data-action="toggle-skill"]');
    if (again instanceof HTMLElement) again.focus();
    break;
  }
}

/** @param {HTMLFormElement} form */
async function submitImport(form) {
  const input = form.elements.namedItem("file");
  const file = input instanceof HTMLInputElement && input.files ? input.files[0] : null;
  const problem = importFileError(file);
  if (problem) {
    showFieldErrors(form, { file: problem });
    return;
  }
  clearFieldErrors(form);
  const submitter = form.querySelector("button[type=submit]");
  const ok = await confirmDialog({
    title: "Import this skill?",
    message: `${/** @type {File} */ (file).name.slice(0, 120)} is added as a draft (a new skill, or a new version of the skill with the same name). Nothing is applied until you test and approve it.`,
    confirmLabel: "Import skill",
    danger: false,
    opener: submitter instanceof HTMLElement ? submitter : null,
  });
  if (!ok) return;
  const body = new FormData();
  body.append("file", /** @type {File} */ (file), /** @type {File} */ (file).name);
  setBusy(form, true);
  let payload = null;
  try {
    const response = await fetch(skillEndpoints.importZip(), {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json", "X-CSRF-Token": csrfToken() },
      body,
    });
    const type = response.headers.get("content-type") || "";
    try {
      payload = type.includes("application/json") ? await response.json() : await response.text();
    } catch {
      payload = null;
    }
    if (!response.ok) throw new ApiError(errorMessage(response.status, payload), response.status);
  } catch (err) {
    setBusy(form, false);
    showFieldErrors(form, { file: messageOf(err) });
    return;
  }
  setBusy(form, false);
  const id = skillIdFrom(payload);
  announce("Imported as a draft.");
  if (id) window.location.assign(skillEndpoints.page(id));
  else window.location.reload();
}

if (root) {
  root.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-action]") : null;
    if (!(target instanceof HTMLElement) || target.hasAttribute("disabled")) return;
    const action = target.dataset.action;
    if (action === "toggle-skill") toggleCard(target);
    else if (action === "build") startBuild();
    else if (action === "build-stop") stopBuild();
  });

  root.addEventListener("submit", (event) => {
    const form = event.target;
    if (form instanceof HTMLFormElement && form.matches("[data-import-form]")) {
      event.preventDefault();
      submitImport(form);
    }
  });
}
