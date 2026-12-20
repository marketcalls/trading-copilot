// The "Reflect on recent learnings" button: starts a reflection run and shows
// its summary and new proposals live.
//
// POST /api/learning/reflect answers with server-sent events (read with the
// chat's SSE parser, since EventSource cannot POST or send the CSRF header).
// If the server answers with JSON instead (a run started in the background),
// the run is polled on GET /api/learning/runs/{id} until it finishes.
// Stop asks the server to stop the run (POST /api/learning/runs/{id}/stop):
// closing the stream alone would not, because the run lives in its own task.
//
// The summary is model text: it is shown with textContent only. Each new
// proposal is rendered by the server (GET /learning/partials/proposals/{id})
// and appended by htmx, so it arrives escaped like every other card.

import { SSEParser } from "../chat/sse.js";
import { ApiError, csrfToken, endpoints, errorMessage, requestJson } from "./api.js";
import { announce, swapFromServer } from "./dom.js";
import { FINAL_RUN_STATUSES, findRun, initialRunState, reduceRunEvent, runStatusText } from "./helpers.js";
import { RunStopper, activeRunIdFrom } from "./stop.js";

const POLL_MS = 2000;
const POLL_LIMIT = 450; // 15 minutes; a run that takes longer is reported, not waited on.

/** @type {AbortController | null} */
let controller = null;
/** Sends Stop to the server run (stop.js), also before the run id is known. */
let stopper = /** @type {RunStopper | null} */ (null);

function el(id) {
  return document.getElementById(id);
}

function render(state, shown) {
  if (state.runId && stopper) stopper.setRunId(state.runId);
  const status = el("reflect-status");
  const summary = el("reflect-summary");
  const output = el("reflect-output");
  if (status) status.textContent = runStatusText(state);
  if (summary) summary.textContent = state.summary;
  if (output) output.classList.remove("hidden");
  const list = el("reflect-proposals");
  if (!list) return;
  const finished = state.status === "done" || state.status === "error";
  if (finished && !state.proposalIds.length && !list.childElementCount) {
    list.textContent = "None.";
  }
  for (const id of state.proposalIds) {
    if (shown.has(id)) continue;
    shown.add(id);
    const slot = document.createElement("div");
    list.append(slot);
    swapFromServer(endpoints.proposalCard(id), slot, "outerHTML").catch(() => slot.remove());
  }
}

function setRunning(running) {
  const start = /** @type {HTMLButtonElement | null} */ (el("reflect-start"));
  const stop = el("reflect-stop");
  const spinner = el("reflect-spinner");
  if (start) {
    start.disabled = running;
    start.setAttribute("aria-disabled", running ? "true" : "false");
  }
  if (stop) stop.classList.toggle("hidden", !running);
  if (spinner) spinner.classList.toggle("hidden", !running);
}

async function refreshHistory() {
  const history = el("runs-history");
  if (history) await swapFromServer("/learning/partials/runs", history).catch(() => undefined);
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => {
      clearTimeout(timer);
      reject(signal.reason);
    });
  });
}

async function poll(state, shown, signal) {
  let current = state;
  for (let i = 0; i < POLL_LIMIT && current.runId; i++) {
    await sleep(POLL_MS, signal);
    const run = findRun(await requestJson(endpoints.run(current.runId)), current.runId);
    if (!run) continue;
    const ids = Array.isArray(run.proposal_ids) ? run.proposal_ids : [];
    if (FINAL_RUN_STATUSES.includes(String(run.status))) {
      const failed = ["error", "failed"].includes(String(run.status));
      const event = failed
        ? { event: "error", data: run.error || { detail: "The reflection run failed." } }
        : { event: "done", data: { summary: run.summary || "", proposal_ids: ids } };
      current = reduceRunEvent(current, event);
      render(current, shown);
      return current;
    }
    current = reduceRunEvent(current, { event: "summary", data: { summary: run.summary || "" } });
    render(current, shown);
  }
  return current;
}

async function readStream(response, shown, signal) {
  const headerId = response.headers.get("x-reflection-run");
  let state = reduceRunEvent(initialRunState(), { event: "start", data: headerId ? { run_id: headerId } : {} });
  render(state, shown);
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SSEParser();
  const onAbort = () => reader.cancel().catch(() => undefined);
  signal.addEventListener("abort", onAbort);
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      for (const event of parser.feed(decoder.decode(value, { stream: true }))) {
        state = reduceRunEvent(state, event);
        render(state, shown);
      }
    }
    for (const event of parser.feed(decoder.decode())) {
      state = reduceRunEvent(state, event);
    }
    parser.end();
  } finally {
    signal.removeEventListener("abort", onAbort);
  }
  if (signal.aborted) throw signal.reason;
  if (state.status === "running") {
    // The stream ended without a final event: report what we have.
    state = { ...state, status: "done" };
  }
  render(state, shown);
  return state;
}

export async function startReflection() {
  if (controller) return;
  controller = new AbortController();
  const { signal } = controller;
  const ownController = controller;
  stopper = new RunStopper({
    stop: (runId) => requestJson(endpoints.stopRun(runId), { method: "POST", body: {} }),
    lookupActive: async () => activeRunIdFrom(await requestJson(`${endpoints.runs()}?limit=1`)),
    abort: () => ownController.abort(new DOMException("Stopped", "AbortError")),
  });
  const shown = new Set();
  const list = el("reflect-proposals");
  if (list) list.replaceChildren();
  setRunning(true);
  announce("Reflection started.");
  let state = initialRunState();
  try {
    const response = await fetch(endpoints.reflect(), {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: {
        Accept: "text/event-stream, application/json",
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken(),
      },
      body: JSON.stringify({}),
      signal,
    });
    const type = response.headers.get("content-type") || "";
    if (!response.ok) {
      let body = null;
      try {
        body = type.includes("application/json") ? await response.json() : await response.text();
      } catch {
        body = null;
      }
      throw new ApiError(errorMessage(response.status, body), response.status);
    }
    if (type.includes("text/event-stream") && response.body) {
      state = await readStream(response, shown, signal);
    } else {
      const payload = await response.json();
      state = reduceRunEvent(initialRunState(), { event: "start", data: payload });
      render(state, shown);
      state = await poll(state, shown, signal);
    }
  } catch (err) {
    if (signal.aborted) {
      state = { ...state, status: "error", error: "Stopped. Proposals made so far are kept." };
    } else {
      const message = err instanceof Error ? err.message : String(err);
      state = reduceRunEvent(state, { event: "error", data: { detail: message } });
    }
    render(state, shown);
  } finally {
    controller = null;
    stopper?.dispose();
    stopper = null;
    setRunning(false);
    announce(runStatusText(state));
    refreshHistory();
  }
}

export async function stopReflection() {
  if (!controller || !stopper) return;
  const status = el("reflect-status");
  if (status) status.textContent = "Stopping the run...";
  // The stream then ends with a "done" event whose status is "stopped".
  const outcome = await stopper.request();
  if (outcome === "aborted" && status) status.textContent = "The stop request failed; the page stopped listening.";
}
