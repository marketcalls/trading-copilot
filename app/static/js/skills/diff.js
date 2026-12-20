// The version diff of the skill detail page: pure functions, no DOM.
//
// A version (the JSON the server embeds, app/api/skills_views.py:diff_data)
// is turned into lines per section (description, triggers, steps, tool
// parameters, tools, examples), and each section is compared with a longest common
// subsequence line diff. The result is shown unified (one column of
// same/del/add lines) or side by side (deleted and added runs paired row by
// row). Every line is plain text; detail.js puts it on the page with
// textContent only.
//
// Unit tested under node (tests/js/skills_diff.test.mjs).

export const SECTIONS = Object.freeze([
  ["description", "Description"],
  ["triggers", "Triggers"],
  ["steps", "Steps"],
  ["params", "Tool parameters"],
  ["allowed_tools", "Tools"],
  ["examples", "Examples"],
]);

const EXAMPLE_LABELS = Object.freeze({
  lesson: "Lesson",
  attachment: "Image",
  chart_snapshot: "Chart snapshot",
});

const TRIGGER_LABELS = Object.freeze([
  ["symbols", "Symbols"],
  ["exchanges", "Exchanges"],
  ["timeframes", "Timeframes"],
  ["task_tags", "Task tags"],
  ["phrases", "Phrases"],
]);

// Above this many cells the quadratic table is skipped and the section is
// shown as all removed then all added: still correct, just less precise.
export const MAX_LCS_CELLS = 250_000;

/** JSON with sorted object keys, so equal params always print the same. */
export function stableJson(value) {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
  if (value && typeof value === "object") {
    const keys = Object.keys(value).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${stableJson(value[k])}`).join(",")}}`;
  }
  return JSON.stringify(value === undefined ? null : value);
}

function strings(value) {
  if (!Array.isArray(value)) return [];
  return value.map((v) => String(v ?? "").trim()).filter(Boolean);
}

/**
 * The lines one version is compared by, per section.
 * @param {any} version
 * @returns {Record<string, string[]>}
 */
export function versionLines(version) {
  const v = version && typeof version === "object" ? version : {};
  const description = String(v.description ?? "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  // A renamed version shows as a changed Title line in the description section.
  if (String(v.title ?? "").trim()) description.unshift(`Title: ${String(v.title).trim()}`);

  const triggers = [];
  const t = v.triggers && typeof v.triggers === "object" ? v.triggers : {};
  for (const [key, label] of TRIGGER_LABELS) {
    const values = strings(t[key]);
    if (values.length) triggers.push(`${label}: ${values.join(", ")}`);
  }
  if (!triggers.length) triggers.push("Every chart");

  const steps = [];
  const list = Array.isArray(v.steps) ? v.steps : [];
  list.forEach((step, index) => {
    const s = typeof step === "string" ? { text: step } : step && typeof step === "object" ? step : {};
    let line = `${index + 1}. ${String(s.text ?? "").trim()}`;
    if (s.tool) {
      const params = s.params && typeof s.params === "object" && Object.keys(s.params).length;
      line += ` [${String(s.tool)}${params ? ` ${stableJson(s.params)}` : ""}]`;
    }
    steps.push(line);
  });

  const params = [];
  const p = v.params && typeof v.params === "object" && !Array.isArray(v.params) ? v.params : {};
  for (const key of Object.keys(p).sort()) {
    const value = p[key];
    params.push(`${key} = ${typeof value === "string" ? value : stableJson(value)}`);
  }

  const allowedTools = strings(v.allowed_tools);

  // Examples are part of the skill (images are sent to a vision model as
  // few-shot examples), so swapping or dropping one is a visible change.
  const examples = [];
  const exampleList = Array.isArray(v.examples) ? v.examples : [];
  for (const item of exampleList) {
    if (!item || typeof item !== "object") continue;
    const label = EXAMPLE_LABELS[item.kind] || "Example";
    let line = `${label} ${String(item.ref_id ?? "").trim() || "(unknown)"}`;
    if (item.title) line += `: ${String(item.title).trim()}`;
    if (item.caption) line += ` (caption: ${String(item.caption).trim()})`;
    examples.push(line);
  }

  return { description, triggers, steps, params, allowed_tools: allowedTools, examples };
}

/**
 * A line diff, oldest first: [{op: "same" | "del" | "add", text}].
 * Within a changed run, deletions come before additions.
 * @param {string[]} a
 * @param {string[]} b
 */
export function lineDiff(a, b) {
  const n = a.length;
  const m = b.length;
  if (n * m > MAX_LCS_CELLS) {
    return [...a.map((text) => ({ op: "del", text })), ...b.map((text) => ({ op: "add", text }))];
  }
  // lcs[i][j]: length of the common subsequence of a[i..] and b[j..].
  const lcs = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }
  const out = [];
  let dels = [];
  let adds = [];
  const flush = () => {
    out.push(...dels, ...adds);
    dels = [];
    adds = [];
  };
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      flush();
      out.push({ op: "same", text: a[i] });
      i++;
      j++;
    } else if (lcs[i + 1][j] >= lcs[i][j + 1]) {
      dels.push({ op: "del", text: a[i++] });
    } else {
      adds.push({ op: "add", text: b[j++] });
    }
  }
  while (i < n) dels.push({ op: "del", text: a[i++] });
  while (j < m) adds.push({ op: "add", text: b[j++] });
  flush();
  return out;
}

/**
 * Compare two versions section by section.
 * @param {any} from
 * @param {any} to
 * @returns {{sections: {key: string, label: string, rows: {op: string, text: string}[], changed: boolean}[], changed: number}}
 */
export function diffVersions(from, to) {
  const a = versionLines(from);
  const b = versionLines(to);
  const sections = SECTIONS.map(([key, label]) => {
    const rows = lineDiff(a[key], b[key]);
    return { key, label, rows, changed: rows.some((r) => r.op !== "same") };
  });
  return { sections, changed: sections.filter((s) => s.changed).length };
}

/**
 * Side-by-side rows: unchanged lines on both sides, and each run of deleted
 * lines paired with the run of added lines that follows it.
 * @param {{op: string, text: string}[]} rows
 * @returns {{left: {op: string, text: string} | null, right: {op: string, text: string} | null}[]}
 */
export function splitRows(rows) {
  const out = [];
  let i = 0;
  while (i < rows.length) {
    const row = rows[i];
    if (row.op === "same") {
      out.push({ left: row, right: row });
      i++;
      continue;
    }
    const dels = [];
    const adds = [];
    while (i < rows.length && rows[i].op === "del") dels.push(rows[i++]);
    while (i < rows.length && rows[i].op === "add") adds.push(rows[i++]);
    const length = Math.max(dels.length, adds.length);
    for (let k = 0; k < length; k++) out.push({ left: dels[k] || null, right: adds[k] || null });
  }
  return out;
}

/**
 * The version object with this number from the embedded list, or null.
 * @param {any[]} versions
 * @param {unknown} number
 */
export function findVersion(versions, number) {
  const wanted = Number(number);
  if (!Number.isInteger(wanted) || !Array.isArray(versions)) return null;
  return versions.find((v) => v && Number(v.version) === wanted) || null;
}

/** "3 sections changed" style summary. */
export function diffSummary(result, fromVersion, toVersion) {
  if (Number(fromVersion) === Number(toVersion)) return `v${toVersion} compared with itself: no changes.`;
  if (!result.changed) return `No differences between v${fromVersion} and v${toVersion}.`;
  const names = result.sections.filter((s) => s.changed).map((s) => s.label.toLowerCase());
  return `v${fromVersion} to v${toVersion}: changes in ${names.join(", ")}.`;
}
