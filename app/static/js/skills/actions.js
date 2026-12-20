// Actions shared by the Skills library and the skill detail page.
//
// Each returns true when the server accepted the change; the caller then
// re-renders the affected part of the page from the server.

import { requestJson } from "../learning/api.js";
import { skillEndpoints } from "./api.js";
import { announce, confirmDialog, messageOf, setBusy, showError } from "./dom.js";

/**
 * Enable or disable the skill named by the switch's data-skill-id (disabling
 * asks for a confirmation first).
 * @param {HTMLElement} button
 * @returns {Promise<boolean>}
 */
export async function toggleSkill(button) {
  const card = /** @type {HTMLElement | null} */ (button.closest("[data-skill-id].card, #skill-detail"));
  const id = button.dataset.skillId || "";
  if (!card || !id) return false;
  const enable = button.dataset.enabled !== "1";
  if (!enable) {
    // Disabling takes effect on the next answer; enabling needs no warning.
    const ok = await confirmDialog({
      title: "Disable this skill?",
      message: "The Analyst stops listing and following it from the next answer. Its versions are kept and you can enable it again.",
      confirmLabel: "Disable skill",
      opener: button,
    });
    if (!ok) return false;
  }
  const slot = /** @type {HTMLElement | null} */ (card.querySelector("[data-skill-error]"));
  showError(slot, "");
  setBusy(card, true);
  try {
    await requestJson(skillEndpoints.toggle(id, enable), { method: "POST", body: {} });
  } catch (err) {
    setBusy(card, false);
    showError(slot, messageOf(err));
    return false;
  }
  announce(enable ? "Skill enabled." : "Skill disabled.");
  return true;
}
