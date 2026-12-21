// State of a Skill-builder run as its server-sent events arrive: pure, no DOM.
//
// POST /api/skills/build streams events; this reducer turns them into what
// the library page shows (builder.js renders it):
//   start      {run_id}
//   delta      {text}                     builder notes (model text)
//   tool_start {name} / tool_end {name, result?}
//   draft      {skill_id, skill_version_id?, version?, title?, kind?}
//              (also skill_draft / skill_edit; kind "edit" for a new version
//              of an existing skill)
//   replay     {skill_id?, skill_version_id?, version?, pass_rate,
//               previous_pass_rate?, lessons_passed?, lessons_matched?,
//               lessons_skipped?}        (also replay_result / test_run, or a
//              run_replay tool_end whose result carries a pass_rate)
//   done       {summary?, status?, drafts?: [...], replays?: [...]}
//   error      {detail | message}
// Unknown events are ignored, so the server can add events safely. Ids that
// fail the id check are dropped: they would end up in URLs.
//
// Unit tested under node (tests/js/skills_build.test.mjs).

export const MAX_LOG_CHARS = 20_000;
export const FINAL_STATUSES = Object.freeze(["done", "stopped", "error"]);

const SAFE_ID = /^[A-Za-z0-9_-]{1,80}$/;

/** @returns {BuildState} */
export function initialBuildState() {
  return {
    status: "idle",
    runId: null,
    log: "",
    tool: null,
    drafts: [],
    replays: [],
    summary: "",
    error: "",
  };
}

/**
 * @typedef {{skillId: string, versionId: string | null, version: number | null, title: string, isEdit: boolean}} Draft
 * @typedef {{key: string, skillId: string | null, versionId: string | null, version: number | null, passRate: number | null, previousPassRate: number | null, passed: number | null, matched: number | null, skipped: number | null}} Replay
 * @typedef {{status: string, runId: string | null, log: string, tool: string | null, drafts: Draft[], replays: Replay[], summary: string, error: string}} BuildState
 */

function obj(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function safeId(value) {
  const text = String(value ?? "");
  return SAFE_ID.test(text) ? text : null;
}

function int(value) {
  const n = Number(value);
  return value !== null && value !== undefined && value !== "" && Number.isFinite(n) ? Math.trunc(n) : null;
}

/** A pass rate as a 0..1 fraction (a percentage is scaled down), or null. */
export function toRate(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return null;
  return n > 1 ? n / 100 : n;
}

export function percentText(rate) {
  return rate === null || rate === undefined ? "none" : `${Math.round(rate * 100)}%`;
}

function appendLog(log, text) {
  const next = log + text;
  return next.length > MAX_LOG_CHARS ? next.slice(next.length - MAX_LOG_CHARS) : next;
}

function toDraft(data, eventName) {
  const d = obj(data);
  const skillId = safeId(d.skill_id ?? obj(d.skill).id);
  if (!skillId) return null;
  return {
    skillId,
    versionId: safeId(d.skill_version_id ?? d.version_id),
    version: int(d.version),
    title: String(d.title ?? d.name ?? obj(d.skill).title ?? "").slice(0, 200),
    isEdit: eventName === "skill_edit" || d.kind === "edit",
  };
}

function toReplay(data) {
  const d = obj(data);
  const passRate = toRate(d.pass_rate);
  const skillId = safeId(d.skill_id);
  const versionId = safeId(d.skill_version_id ?? d.version_id);
  if (passRate === null && !skillId && !versionId) return null;
  const version = int(d.version);
  return {
    key: versionId || `${skillId || "?"}:${version ?? "?"}`,
    skillId,
    versionId,
    version,
    passRate,
    previousPassRate: toRate(d.previous_pass_rate),
    passed: int(d.lessons_passed),
    matched: int(d.lessons_matched),
    skipped: int(d.lessons_skipped),
  };
}

function upsert(list, item, same) {
  const index = list.findIndex((existing) => same(existing, item));
  if (index < 0) return [...list, item];
  const copy = list.slice();
  copy[index] = { ...copy[index], ...item };
  return copy;
}

function errorText(data) {
  const d = obj(data);
  const detail = d.detail ?? d.message ?? d.error ?? (typeof data === "string" ? data : "");
  if (detail && typeof detail === "object" && typeof detail.message === "string") return detail.message;
  return String(detail || "The builder run failed.").slice(0, 500);
}

/**
 * @param {BuildState} state
 * @param {{event: string, data: unknown}} event
 * @returns {BuildState}
 */
export function reduceBuildEvent(state, event) {
  const name = String(event?.event || "message");
  const data = event?.data;
  const d = obj(data);
  switch (name) {
    case "start": {
      const runId = safeId(d.run_id ?? d.id) ?? state.runId;
      return { ...state, status: "running", runId, error: "" };
    }
    case "delta":
    case "message": {
      const text = typeof data === "string" ? data : String(d.text ?? d.content ?? "");
      return text ? { ...state, log: appendLog(state.log, text) } : state;
    }
    case "tool_start":
      return { ...state, tool: String(d.name ?? d.tool ?? "").slice(0, 80) || null };
    case "tool_end": {
      const toolName = String(d.name ?? d.tool ?? "");
      const next = { ...state, tool: null };
      const result = obj(d.result);
      if (toolName === "run_replay" && "pass_rate" in result) {
        const replay = toReplay(result);
        if (replay) next.replays = upsert(state.replays, replay, (a, b) => a.key === b.key);
      }
      return next;
    }
    case "draft":
    case "skill_draft":
    case "skill_edit": {
      const draft = toDraft(data, name);
      if (!draft) return state;
      return { ...state, drafts: upsert(state.drafts, draft, (a, b) => a.skillId === b.skillId) };
    }
    case "replay":
    case "replay_result":
    case "test_run": {
      const replay = toReplay(data);
      if (!replay) return state;
      return { ...state, replays: upsert(state.replays, replay, (a, b) => a.key === b.key) };
    }
    case "done": {
      const status = String(d.status || "");
      const final = status === "stopped" ? "stopped" : status === "error" ? "error" : "done";
      // The final event repeats every draft and replay of the run: merge them,
      // so a draft whose own event was missed still shows.
      let { drafts, replays } = state;
      for (const item of Array.isArray(d.drafts) ? d.drafts : []) {
        const draft = toDraft(item, "draft");
        if (draft) drafts = upsert(drafts, draft, (x, y) => x.skillId === y.skillId);
      }
      for (const item of Array.isArray(d.replays) ? d.replays : []) {
        const replay = toReplay(item);
        if (replay) replays = upsert(replays, replay, (x, y) => x.key === y.key);
      }
      return {
        ...state,
        drafts,
        replays,
        status: final,
        tool: null,
        summary: typeof d.summary === "string" ? d.summary : state.summary,
        error: final === "error" ? errorText(d.error ?? data) : state.error,
      };
    }
    case "error":
      return { ...state, status: "error", tool: null, error: errorText(data) };
    default:
      return state;
  }
}

/** The title of the skill a replay belongs to, from the drafts seen so far. */
export function replayTitle(state, replay) {
  const draft = state.drafts.find(
    (d) => (replay.skillId && d.skillId === replay.skillId) || (replay.versionId && d.versionId === replay.versionId),
  );
  const name = draft?.title || "Skill";
  const version = replay.version ?? draft?.version;
  return version === null || version === undefined ? name : `${name} v${version}`;
}

/** One line of text for a replay result. */
export function replayText(state, replay) {
  let text = `${replayTitle(state, replay)}: pass rate ${percentText(replay.passRate)}`;
  if (replay.matched !== null) {
    text += ` (${replay.passed ?? 0} of ${replay.matched} matching lesson${replay.matched === 1 ? "" : "s"}`;
    text += replay.skipped ? `, ${replay.skipped} skipped)` : ")";
  }
  if (replay.previousPassRate !== null) text += `, previous version ${percentText(replay.previousPassRate)}`;
  return `${text}.`;
}

/** The status line under the build button. */
export function buildStatusText(state) {
  const drafts = state.drafts.length;
  const count = `${drafts} draft${drafts === 1 ? "" : "s"}`;
  switch (state.status) {
    case "idle":
      return "";
    case "running":
      return state.tool ? `Building skills: ${state.tool.replace(/_/g, " ")}...` : `Building skills... ${count} so far.`;
    case "done":
      return `Finished: ${count}. Review them below before approving.`;
    case "stopped":
      return `Stopped. ${count} made so far are kept.`;
    case "error":
      return `The builder run failed: ${state.error || "unknown error"}`;
    default:
      return "";
  }
}

/**
 * Builder notes as plain text: the model writes Markdown, and the notes are
 * shown with textContent, so its markers would show as literal "**". Bold,
 * italic underscores, inline code, headings and links lose their markers;
 * "* " bullets become "- ". Single asterisks are kept (they may be a sum).
 * @param {unknown} text
 * @returns {string}
 */
export function plainNotes(text) {
  return String(text ?? "")
    .split("\n")
    .map((line) =>
      line
        .replace(/^(\s*)#{1,6}\s+/, "$1")
        .replace(/^(\s*)[*+]\s+/, "$1- ")
        .replace(/\*\*(.+?)\*\*/g, "$1")
        .replace(/__(.+?)__/g, "$1")
        .replace(/`([^`]+)`/g, "$1")
        .replace(/\[([^\]]+)\]\([^)\s]*\)/g, "$1"),
    )
    .join("\n");
}

/** Filter keys the Skills library page reads from its address. */
const LIBRARY_FILTER_KEYS = Object.freeze(["status", "timeframe", "tag", "q"]);

/**
 * The library partial's URL with the page's own filters (only known keys).
 * @param {string} search the page's location.search
 */
export function libraryUrl(search) {
  const from = new URLSearchParams(String(search || ""));
  const out = new URLSearchParams();
  for (const key of LIBRARY_FILTER_KEYS) {
    const value = from.get(key);
    if (value) out.set(key, value.slice(0, 100));
  }
  const query = out.toString();
  return `/skills/partials/library${query ? `?${query}` : ""}`;
}
