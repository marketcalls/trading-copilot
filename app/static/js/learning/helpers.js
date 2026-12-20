// Pure helpers for the Learning page: edit-form validation per proposal kind,
// value coercion for preference changes, and the reducer that folds the
// reflection run's event stream into a small state object.
//
// No DOM and no network here, so every function is unit tested under node
// (tests/js/learning_helpers.test.mjs).

/** Proposal kinds the page knows how to show; anything else is view-only. */
export const PROPOSAL_KINDS = Object.freeze(["memory", "best_practice", "preference", "skill_draft"]);

/** Kinds that can be edited before approval. A skill draft waits for Phase 8. */
export const EDITABLE_KINDS = Object.freeze(["memory", "best_practice", "preference"]);

// Mirrors app/services/learning/content.py and memory_store.py; the server
// checks again, these only give an early, specific message.
export const LIMITS = Object.freeze({
  title: 200,
  memory: 500,
  memoryMin: 3,
  body: 4000,
  rule: 300,
  rules: 12,
  topics: 8,
  topic: 40,
  reason: 1000,
});

const TOPIC_RE = /^[a-z0-9][a-z0-9 _-]{0,39}$/;

/** Task tags a scope may name (app/services/learning/scope.py TASK_TAGS). */
export const TASK_TAGS = Object.freeze([
  "balance_zone",
  "indicator",
  "support_resistance",
  "swing",
  "topdown",
  "trend",
  "zone",
]);
const SCOPE_VALUE_RE = /^[A-Za-z0-9][A-Za-z0-9_.&-]{0,39}$/;
const MAX_SCOPE_VALUES = 12;

/**
 * Read the scope inputs of an edit form (comma separated) into a scope
 * object. Returns null when the form has no scope inputs, so the request
 * leaves the scope as it is. Tags are lower-cased; the server maps synonyms
 * and checks every value again.
 *
 * @param {Record<string, string>} fields
 * @returns {{scope: Record<string, string[]>, errors: Record<string, string>} | null}
 */
export function parseScope(fields) {
  if (!("scope_symbols" in fields || "scope_timeframes" in fields || "scope_task_tags" in fields)) return null;
  const errors = /** @type {Record<string, string>} */ ({});
  const split = (raw) => {
    const seen = new Set();
    const out = [];
    for (const part of String(raw ?? "").split(/[,\n]/)) {
      const value = part.trim();
      if (value && !seen.has(value)) {
        seen.add(value);
        out.push(value);
      }
    }
    return out;
  };
  const symbols = split(fields.scope_symbols).map((v) => v.toUpperCase());
  const exchanges = split(fields.scope_exchanges).map((v) => v.toUpperCase());
  const timeframes = split(fields.scope_timeframes);
  const tags = split(fields.scope_task_tags).map((v) => v.toLowerCase().replace(/\s+/g, "_"));
  for (const [name, values] of [
    ["scope_symbols", symbols],
    ["scope_timeframes", timeframes],
    ["scope_task_tags", tags],
  ]) {
    if (values.length > MAX_SCOPE_VALUES) errors[name] = `Use at most ${MAX_SCOPE_VALUES} values.`;
    else if (values.some((v) => !SCOPE_VALUE_RE.test(v))) errors[name] = "Use short codes separated by commas.";
  }
  return {
    scope: { symbols, exchanges, timeframes, task_tags: tags },
    errors,
  };
}

/**
 * Split a comma or newline separated topic list into unique, trimmed topics.
 * @param {string} raw
 * @returns {string[]}
 */
export function parseTopics(raw) {
  const seen = new Set();
  const out = [];
  for (const part of String(raw ?? "").split(/[,\n]/)) {
    const topic = part.trim().toLowerCase().replace(/\s+/g, " ");
    if (!topic || seen.has(topic)) continue;
    seen.add(topic);
    out.push(topic);
  }
  return out;
}

/**
 * One rule per non-empty line; a leading list marker ("-", "*", "1.") is dropped
 * because people paste rules from Markdown.
 * @param {string} raw
 * @returns {string[]}
 */
export function parseRules(raw) {
  return String(raw ?? "")
    .split(/\r?\n/)
    .map((line) => line.replace(/^\s*(?:[-*]|\d+[.)])\s+/, "").trim())
    .filter(Boolean);
}

/** Field types the server sends on each preference input (data-type). */
export const PREF_TYPES = Object.freeze(["int", "float", "bool", "list", "json", "text"]);

/**
 * Read the text typed for a preference by the field's declared type
 * (from AnalysisPrefs on the server), or null when the type is unknown.
 * @param {string} type
 * @param {string} text
 * @param {unknown} oldValue
 */
function coerceByType(type, text, oldValue) {
  switch (type) {
    case "int": {
      if (text === "" || !Number.isFinite(Number(text))) return { ok: false, error: "Enter a number." };
      const value = Number(text);
      if (!Number.isInteger(value)) return { ok: false, error: "Enter a whole number." };
      return { ok: true, value };
    }
    case "float":
      if (text === "" || !Number.isFinite(Number(text))) return { ok: false, error: "Enter a number." };
      return { ok: true, value: Number(text) };
    case "bool":
      return coerceValue(true, text);
    case "list":
      return coerceValue(Array.isArray(oldValue) ? oldValue : [], text);
    case "json":
      return parseJson(text);
    case "text":
      if (text === "") return { ok: false, error: "Enter a value." };
      return { ok: true, value: text };
    default:
      return null;
  }
}

/**
 * Turn the text typed for a preference's new value into the field's type.
 * With `type` (int, float, bool, list, json, text from the server) that type
 * decides; without it the type of the old value is used, so "3" stays a
 * number and "true" a boolean. Lists accept commas. Returns {ok: false,
 * error} when the text cannot be read as that type.
 *
 * @param {unknown} oldValue
 * @param {string} raw
 * @param {string} [type]
 * @returns {{ok: true, value: unknown} | {ok: false, error: string}}
 */
export function coerceValue(oldValue, raw, type) {
  const text = String(raw ?? "").trim();
  if (type) {
    const typed = coerceByType(type, text, oldValue);
    if (typed) return typed;
  }
  if (typeof oldValue === "number") {
    if (text === "" || !Number.isFinite(Number(text))) return { ok: false, error: "Enter a number." };
    const value = Number(text);
    if (Number.isInteger(oldValue) && !Number.isInteger(value)) {
      return { ok: false, error: "Enter a whole number." };
    }
    return { ok: true, value };
  }
  if (typeof oldValue === "boolean") {
    const lowered = text.toLowerCase();
    if (["true", "yes", "on", "1"].includes(lowered)) return { ok: true, value: true };
    if (["false", "no", "off", "0"].includes(lowered)) return { ok: true, value: false };
    return { ok: false, error: "Enter true or false." };
  }
  if (Array.isArray(oldValue)) {
    if (text.startsWith("[")) return parseJson(text);
    const items = text.split(",").map((s) => s.trim()).filter(Boolean);
    const numeric = oldValue.length > 0 && oldValue.every((v) => typeof v === "number");
    if (numeric) {
      const nums = items.map(Number);
      if (nums.some((n) => !Number.isFinite(n))) return { ok: false, error: "Enter numbers separated by commas." };
      return { ok: true, value: nums };
    }
    return { ok: true, value: items };
  }
  if (oldValue !== null && typeof oldValue === "object") return parseJson(text);
  // A string, or no previous value: numbers and booleans are read as such,
  // anything else stays text.
  if (oldValue === null || oldValue === undefined) {
    if (text === "") return { ok: false, error: "Enter a value." };
    if (/^-?\d+(\.\d+)?$/.test(text)) return { ok: true, value: Number(text) };
    if (text === "true" || text === "false") return { ok: true, value: text === "true" };
    if (text.startsWith("[") || text.startsWith("{")) return parseJson(text);
  }
  if (text === "") return { ok: false, error: "Enter a value." };
  return { ok: true, value: text };
}

function parseJson(text) {
  try {
    return { ok: true, value: JSON.parse(text) };
  } catch {
    return { ok: false, error: "Enter valid JSON." };
  }
}

/**
 * Validate the inline "Edit then approve" form of one proposal and build the
 * request body. `fields` holds the raw form values by name; `original` is the
 * proposal's current content (used to keep keys the form does not show, and
 * for preference value types).
 *
 * `types` maps a preference field to its declared type (the inputs'
 * data-type), so a float whose proposed value is whole still accepts 4.5.
 * When the form has scope inputs, the body carries the edited scope.
 *
 * @param {string} kind
 * @param {Record<string, string>} fields
 * @param {Record<string, unknown>} [original]
 * @param {Record<string, string>} [types]
 * @returns {{ok: true, body: {title: string, content: Record<string, unknown>, scope?: Record<string, string[]>}} |
 *           {ok: false, errors: Record<string, string>}}
 */
export function validateEdit(kind, fields, original = {}, types = {}) {
  const errors = /** @type {Record<string, string>} */ ({});
  const title = String(fields.title ?? "").trim();
  if (!title) errors.title = "A title is required.";
  else if (title.length > LIMITS.title) errors.title = `Keep the title under ${LIMITS.title} characters.`;

  /** @type {Record<string, unknown>} */
  let content = { ...(original || {}) };

  if (!EDITABLE_KINDS.includes(kind)) {
    errors.form = "This proposal cannot be edited here.";
  } else if (kind === "memory") {
    const result = validateMemoryFields(fields);
    Object.assign(errors, result.errors);
    content = { ...content, memory: result.memory, topics: result.topics };
    delete content.text;
  } else if (kind === "best_practice") {
    const body = String(fields.body ?? "").trim();
    const rules = parseRules(fields.rules ?? "");
    if (!rules.length) errors.rules = "Add at least one rule (one per line).";
    else if (rules.length > LIMITS.rules) errors.rules = `Use at most ${LIMITS.rules} rules.`;
    else if (rules.some((r) => r.length > LIMITS.rule)) errors.rules = `Keep each rule under ${LIMITS.rule} characters.`;
    if (body.length > LIMITS.body) errors.body = `Keep the description under ${LIMITS.body} characters.`;
    content = { ...content, body, rules };
  } else if (kind === "preference") {
    // content.changes is {field: proposed value}; each field has an input
    // named "pref:<field>". The proposed value gives the type to read back.
    const changes = content.changes && typeof content.changes === "object" && !Array.isArray(content.changes)
      ? /** @type {Record<string, unknown>} */ (content.changes)
      : {};
    const next = /** @type {Record<string, unknown>} */ ({});
    const names = Object.keys(changes);
    if (!names.length) errors.form = "This preference change has no fields.";
    for (const name of names) {
      const result = coerceValue(changes[name], fields[`pref:${name}`] ?? "", types[name]);
      if (result.ok) next[name] = result.value;
      else errors[`pref:${name}`] = result.error;
    }
    content = { ...content, changes: next };
  }
  // A preference change is global, so its form has no scope inputs.
  const scoped = kind === "preference" ? null : parseScope(fields);
  if (scoped) Object.assign(errors, scoped.errors);
  if (Object.keys(errors).length) return { ok: false, errors };
  const body = /** @type {{title: string, content: Record<string, unknown>, scope?: Record<string, string[]>}} */ ({ title, content });
  if (scoped) body.scope = scoped.scope;
  return { ok: true, body };
}

/**
 * Memory text and topics, as typed in a proposal edit or a memory edit.
 * @param {Record<string, string>} fields
 * @returns {{memory: string, topics: string[], errors: Record<string, string>}}
 */
export function validateMemoryFields(fields) {
  const errors = /** @type {Record<string, string>} */ ({});
  const memory = String(fields.memory ?? "").replace(/\s+/g, " ").trim();
  if (memory.length < LIMITS.memoryMin) errors.memory = "Write the memory in a few words.";
  else if (memory.length > LIMITS.memory) errors.memory = `Keep the memory under ${LIMITS.memory} characters.`;
  const topics = parseTopics(fields.topics ?? "");
  if (topics.length > LIMITS.topics) errors.topics = `Use at most ${LIMITS.topics} topics.`;
  else if (topics.some((t) => !TOPIC_RE.test(t))) {
    errors.topics = "Topics are short words: letters, digits, spaces, hyphens or underscores.";
  }
  return { memory, topics, errors };
}

/**
 * The best practice edit form (PATCH body): title, description, rules and,
 * when the form has scope inputs, the scope (a scope change adds a version).
 * @param {Record<string, string>} fields
 * @returns {{ok: true, body: {title: string, body: string, rules: string[]}} |
 *           {ok: false, errors: Record<string, string>}}
 */
export function validateBestPractice(fields) {
  const result = validateEdit("best_practice", fields, {});
  if (!result.ok) return result;
  const content = /** @type {{body: string, rules: string[]}} */ (result.body.content);
  const body = /** @type {{title: string, body: string, rules: string[], scope?: Record<string, string[]>}} */ ({
    title: result.body.title,
    body: content.body,
    rules: content.rules,
  });
  if (result.body.scope) body.scope = result.body.scope;
  return { ok: true, body };
}

/**
 * A rejection needs a reason, so the Reflection agent knows why next time.
 * @param {string} raw
 * @returns {{ok: true, reason: string} | {ok: false, error: string}}
 */
export function validateReason(raw) {
  const reason = String(raw ?? "").trim();
  if (!reason) return { ok: false, error: "Say why, so the same proposal is not made again." };
  if (reason.length > LIMITS.reason) return { ok: false, error: `Keep the reason under ${LIMITS.reason} characters.` };
  return { ok: true, reason };
}

/**
 * @typedef {{
 *   runId: string | null,
 *   status: "idle" | "running" | "done" | "error",
 *   summary: string,
 *   proposalIds: string[],
 *   error: string | null,
 *   lessons: number | null,
 *   activity: string,
 *   stopped: boolean,
 * }} RunState
 */

/** @returns {RunState} */
export function initialRunState() {
  return {
    runId: null,
    status: "idle",
    summary: "",
    proposalIds: [],
    error: null,
    lessons: null,
    activity: "",
    stopped: false,
  };
}

function pickId(data) {
  if (!data || typeof data !== "object") return null;
  const value = data.run_id ?? data.reflection_run_id ?? data.id ?? null;
  return value === null || value === undefined ? null : String(value);
}

function proposalId(data) {
  if (!data || typeof data !== "object") return null;
  const inner = data.proposal && typeof data.proposal === "object" ? data.proposal : data;
  const value = inner.proposal_id ?? inner.id ?? null;
  return value === null || value === undefined ? null : String(value);
}

function textOf(data) {
  if (typeof data === "string") return data;
  if (data && typeof data === "object") {
    for (const key of ["text", "delta", "summary", "content"]) {
      if (typeof data[key] === "string") return data[key];
    }
  }
  return "";
}

/**
 * Fold one server-sent event of a reflection run into the state. Unknown
 * events are ignored so the server can add events without breaking the page.
 * Returns a new object; the input is not changed.
 *
 * @param {RunState} state
 * @param {{event: string, data: unknown}} event
 * @returns {RunState}
 */
export function reduceRunEvent(state, event) {
  const next = { ...state, proposalIds: [...state.proposalIds] };
  const data = event.data;
  switch (event.event) {
    case "start":
    case "run":
    case "started": {
      next.status = "running";
      next.runId = pickId(data) ?? next.runId;
      if (data && typeof data === "object" && Array.isArray(data.lesson_ids)) next.lessons = data.lesson_ids.length;
      break;
    }
    case "delta":
    case "summary_delta":
      next.status = "running";
      next.summary += textOf(data);
      break;
    case "summary":
      next.summary = textOf(data);
      break;
    case "tool_start": {
      const name = data && typeof data === "object" && typeof data.name === "string" ? data.name : "";
      next.activity = name ? toolLabel(name) : "";
      break;
    }
    case "tool_end":
      next.activity = "";
      break;
    case "proposal": {
      const id = proposalId(data);
      if (id && !next.proposalIds.includes(id)) next.proposalIds.push(id);
      break;
    }
    case "done":
    case "end":
    case "finished": {
      next.status = "done";
      next.runId = pickId(data) ?? next.runId;
      const summary = data && typeof data === "object" && typeof data.summary === "string" ? data.summary : "";
      if (summary) next.summary = summary;
      next.activity = "";
      if (data && typeof data === "object") {
        const ids = [
          ...(Array.isArray(data.proposal_ids) ? data.proposal_ids : []),
          ...(Array.isArray(data.proposals) ? data.proposals.map(proposalId) : []),
        ];
        for (const raw of ids) {
          if (raw === null || raw === undefined) continue;
          const id = String(raw);
          if (!next.proposalIds.includes(id)) next.proposalIds.push(id);
        }
        if (Array.isArray(data.lesson_ids)) next.lessons = data.lesson_ids.length;
        next.stopped = data.status === "stopped";
      }
      break;
    }
    case "error": {
      next.status = "error";
      next.activity = "";
      const message = textOf(data) || (data && typeof data === "object" && typeof data.detail === "string" ? data.detail : "");
      next.error = message || "The reflection run failed.";
      break;
    }
    default:
      break;
  }
  return next;
}

// Plain words for the Reflection agent's tools while one runs.
const TOOL_LABELS = Object.freeze({
  list_lessons: "Reading the lesson list",
  get_lesson: "Reading a lesson",
  list_existing_knowledge: "Checking what you already approved or rejected",
  propose_memory: "Writing a memory proposal",
  propose_best_practice: "Writing a best practice proposal",
  propose_preference_change: "Writing a preference change proposal",
  propose_skill_draft: "Writing a skill draft",
});

/** @param {string} name */
export function toolLabel(name) {
  return Object.prototype.hasOwnProperty.call(TOOL_LABELS, name) ? TOOL_LABELS[name] : "Working";
}

/**
 * Status text for the live region while a run streams.
 * @param {RunState} state
 */
export function runStatusText(state) {
  const n = state.proposalIds.length;
  const props = `${n} new proposal${n === 1 ? "" : "s"}`;
  const lessons = state.lessons === null ? "" : ` from ${state.lessons} lesson${state.lessons === 1 ? "" : "s"}`;
  switch (state.status) {
    case "running":
      return `Reflecting on recent lessons${state.activity ? ` (${state.activity})` : ""}... ${props} so far.`;
    case "done":
      if (state.stopped) return `Reflection stopped: ${props}${lessons}. Nothing is applied until you approve it.`;
      return `Reflection finished: ${props}${lessons}. Nothing is applied until you approve it.`;
    case "error":
      return state.error || "The reflection run failed.";
    default:
      return "";
  }
}

/**
 * The run with `runId` in a runs API answer, or null. Accepts one run object
 * (GET /api/learning/runs/{id}), a bare list, or {runs: [...]}.
 * @param {unknown} payload
 * @param {string} runId
 */
export function findRun(payload, runId) {
  if (payload && typeof payload === "object" && !Array.isArray(payload) && "id" in payload) {
    return String(/** @type {any} */ (payload).id) === String(runId) ? payload : null;
  }
  const list = Array.isArray(payload)
    ? payload
    : payload && typeof payload === "object" && Array.isArray(/** @type {any} */ (payload).runs)
      ? /** @type {any} */ (payload).runs
      : [];
  return list.find((run) => run && String(run.id) === String(runId)) ?? null;
}

/** Run statuses that mean the run will not change any more. */
export const FINAL_RUN_STATUSES = Object.freeze(["complete", "stopped", "done", "finished", "completed", "succeeded", "failed", "error", "cancelled"]);
