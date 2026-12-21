// The "Build skills from recent learnings" button on the Skills library.
//
// POST /api/skills/build answers with server-sent events, read with the
// chat's SSE reader (EventSource cannot POST or send the CSRF header). The
// reducer in build_state.js turns events into state; this module renders it:
// - builder notes (model text) go into #build-log with textContent only,
//   their Markdown markers removed first (plainNotes);
// - each replay result is one text line in #build-replays;
// - each new draft is rendered by the server (GET /skills/partials/card/{id})
//   and appended to #build-drafts by htmx, so it arrives escaped; a new
//   version of a skill already in the list refreshes that card in place.
// Stop asks the server to stop the run (POST /api/skills/build/runs/{id}/stop):
// the run lives in its own task, so closing the stream alone would not stop
// it. The stream then ends with a "done" event whose status is "stopped".
// Drafts already stored stay, and the history is re-rendered at the end. When
// the run drafted a new skill, the library list (with its count) is
// re-rendered too, and the new skill's card in the drafts area becomes a note
// pointing at it, so one card is never on the page twice.

import { postSSE } from "../chat/sse.js";
import { requestJson } from "../learning/api.js";
import { skillEndpoints } from "./api.js";
import {
  buildStatusText,
  initialBuildState,
  libraryUrl,
  plainNotes,
  reduceBuildEvent,
  replayText,
} from "./build_state.js";
import { announce, swapFromServer } from "./dom.js";
import { RunStopper, activeRunIdFrom } from "../learning/stop.js";

/** @type {AbortController | null} */
let controller = null;
/** Sends Stop to the server run (learning/stop.js), also before the run id is known. */
let stopper = /** @type {RunStopper | null} */ (null);

function el(id) {
  return document.getElementById(id);
}

/** The card of a skill already on the page, outside the drafts list. */
function cardInLibrary(skillId) {
  for (const card of document.querySelectorAll("#skill-list .card[data-skill-id]")) {
    if (card instanceof HTMLElement && card.dataset.skillId === skillId) return card;
  }
  return null;
}

function cardAnywhere(skillId) {
  for (const card of document.querySelectorAll(".card[data-skill-id]")) {
    if (card instanceof HTMLElement && card.dataset.skillId === skillId) return card;
  }
  return null;
}

/**
 * @param {import("./build_state.js").BuildState} state
 * @param {{drafts: Set<string>, replays: Map<string, string>, added: Map<string, string>}} shown
 */
function render(state, shown) {
  const status = el("build-status");
  const log = el("build-log");
  const output = el("build-output");
  if (status) status.textContent = buildStatusText(state);
  if (log) log.textContent = plainNotes(state.log || state.summary);
  if (output) output.classList.remove("hidden");

  const replays = el("build-replays");
  if (replays) {
    for (const replay of state.replays) {
      const line = replayText(state, replay);
      if (shown.replays.get(replay.key) === line) continue;
      const existed = shown.replays.has(replay.key);
      shown.replays.set(replay.key, line);
      let item = null;
      for (const li of replays.children) {
        if (li instanceof HTMLElement && li.dataset.replayKey === replay.key) item = li;
      }
      if (!item) {
        item = document.createElement("li");
        item.dataset.replayKey = replay.key;
        replays.append(item);
      }
      item.textContent = line;
      // The card shows the last pass rate: fetch it again once the replay is in.
      const card = replay.skillId ? cardAnywhere(replay.skillId) : null;
      if (card && !existed) swapFromServer(skillEndpoints.card(replay.skillId), card).catch(() => undefined);
    }
  }

  const drafts = el("build-drafts");
  if (!drafts) return;
  for (const draft of state.drafts) {
    if (shown.drafts.has(draft.skillId)) continue;
    shown.drafts.add(draft.skillId);
    const existing = cardInLibrary(draft.skillId);
    if (existing) {
      swapFromServer(skillEndpoints.card(draft.skillId), existing).catch(() => undefined);
      const note = document.createElement("p");
      note.className = "text-xs muted";
      note.textContent = `${draft.title || "A skill"}: new version${draft.version ? ` v${draft.version}` : ""} drafted (updated in the list below).`;
      drafts.append(note);
      continue;
    }
    const slot = document.createElement("div");
    shown.added.set(draft.skillId, draft.title || "A skill");
    drafts.append(slot);
    swapFromServer(skillEndpoints.card(draft.skillId), slot, "outerHTML").catch(() => slot.remove());
  }
  const finished = state.status !== "running" && state.status !== "idle";
  if (finished && !state.drafts.length && !drafts.childElementCount) drafts.textContent = "None.";
}

function setRunning(running) {
  const start = /** @type {HTMLButtonElement | null} */ (el("build-start"));
  if (start) {
    start.disabled = running;
    start.setAttribute("aria-disabled", running ? "true" : "false");
  }
  el("build-stop")?.classList.toggle("hidden", !running);
  el("build-spinner")?.classList.toggle("hidden", !running);
}

async function refreshHistory() {
  const history = el("builder-runs");
  if (history) await swapFromServer(skillEndpoints.builderRuns(), history).catch(() => undefined);
}

/**
 * After a run that drafted new skills: re-render the library list (it said
 * "No skills yet" or an old count), then turn each new card in the drafts
 * area into a note, as the library now holds that card.
 * @param {Map<string, string>} added skill id -> title
 */
async function refreshLibrary(added) {
  const library = el("skill-library");
  if (!added.size || !library) return;
  try {
    await swapFromServer(libraryUrl(window.location.search), library);
  } catch {
    return;
  }
  const drafts = el("build-drafts");
  if (!drafts) return;
  for (const [skillId, title] of added) {
    if (!cardInLibrary(skillId)) continue;
    for (const card of drafts.querySelectorAll(".card[data-skill-id]")) {
      if (!(card instanceof HTMLElement) || card.dataset.skillId !== skillId) continue;
      const note = document.createElement("p");
      note.className = "text-xs muted";
      note.dataset.draftNote = skillId;
      note.textContent = `${title}: new skill drafted (in the list below).`;
      card.replaceWith(note);
    }
  }
}

export async function startBuild() {
  if (controller) return;
  controller = new AbortController();
  const { signal } = controller;
  const ownController = controller;
  stopper = new RunStopper({
    stop: (runId) => requestJson(skillEndpoints.stopBuild(runId), { method: "POST", body: {} }),
    lookupActive: async () => activeRunIdFrom(await requestJson("/api/skills/build/runs?limit=1")),
    abort: () => ownController.abort(new DOMException("Stopped", "AbortError")),
  });
  const shown = { drafts: new Set(), replays: new Map(), added: new Map() };
  el("build-drafts")?.replaceChildren();
  el("build-replays")?.replaceChildren();
  setRunning(true);
  announce("Skill builder started.");
  let state = reduceBuildEvent(initialBuildState(), { event: "start", data: {} });
  render(state, shown);
  try {
    await postSSE(skillEndpoints.build(), {}, {
      signal,
      onEvent: (event) => {
        state = reduceBuildEvent(state, event);
        if (state.runId) stopper?.setRunId(state.runId);
        render(state, shown);
      },
    });
    if (state.status === "running") state = { ...state, status: "done" };
  } catch (err) {
    if (signal.aborted) {
      state = { ...state, status: "stopped", tool: null };
    } else {
      const message = err instanceof Error ? err.message : String(err);
      state = reduceBuildEvent(state, { event: "error", data: { detail: message } });
    }
  } finally {
    controller = null;
    stopper?.dispose();
    stopper = null;
    render(state, shown);
    setRunning(false);
    announce(buildStatusText(state));
    refreshHistory();
    refreshLibrary(shown.added);
  }
}

export async function stopBuild() {
  if (!controller || !stopper) return;
  const status = el("build-status");
  if (status) status.textContent = "Stopping the run...";
  // The stream then ends with a "done" event whose status is "stopped".
  const outcome = await stopper.request();
  if (outcome === "aborted" && status) status.textContent = "The stop request failed; the page stopped listening.";
}
