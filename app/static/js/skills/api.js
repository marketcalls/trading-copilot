// URLs and small JSON helpers of the Skills pages.
//
// The fetch wrapper (CSRF header on unsafe methods, the server's "detail" as
// the error text) is the Learning page's, reused as is. Ids and version
// numbers reach URLs only after a strict check, so a tampered data attribute
// cannot change the path.
//
// Unit tested under node (tests/js/skills_build.test.mjs covers the URL rules).

import { ApiError, safeId } from "../learning/api.js";

/** A version number for a URL path: 1 to 6 digits. */
export function safeVersion(value) {
  const text = String(value ?? "");
  if (!/^[0-9]{1,6}$/.test(text)) throw new ApiError("Invalid version.", 400);
  return text;
}

/** A query string with only the version numbers that pass safeVersion. */
function compareQuery(from, to) {
  const parts = [];
  for (const [key, value] of [
    ["from", from],
    ["to", to],
  ]) {
    if (value !== undefined && value !== null && /^[0-9]{1,6}$/.test(String(value))) {
      parts.push(`${key}=${String(value)}`);
    }
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

export const skillEndpoints = Object.freeze({
  build: () => "/api/skills/build",
  stopBuild: (runId) => `/api/skills/build/runs/${safeId(runId)}/stop`,
  importZip: () => "/api/skills/import",
  test: (id, v) => `/api/skills/${safeId(id)}/versions/${safeVersion(v)}/test`,
  approve: (id, v) => `/api/skills/${safeId(id)}/versions/${safeVersion(v)}/approve`,
  reject: (id, v) => `/api/skills/${safeId(id)}/versions/${safeVersion(v)}/reject`,
  rollback: (id) => `/api/skills/${safeId(id)}/rollback`,
  editVersion: (id) => `/api/skills/${safeId(id)}/versions`,
  toggle: (id, on) => `/api/skills/${safeId(id)}/${on ? "enable" : "disable"}`,
  page: (id) => `/skills/${safeId(id)}`,
  card: (id) => `/skills/partials/card/${safeId(id)}`,
  detail: (id, from, to) => `/skills/partials/detail/${safeId(id)}${compareQuery(from, to)}`,
  builderRuns: () => "/skills/partials/builder-runs",
});

/** True when the value is usable as a skill id in a URL. */
export function isSafeId(value) {
  return /^[A-Za-z0-9_-]{1,80}$/.test(String(value ?? ""));
}

/**
 * The skill id in an API answer (import, to-skill, draft events):
 * {skill_id}, {id} or {skill: {id}}. Null when none passes the id check.
 * @param {unknown} payload
 */
export function skillIdFrom(payload) {
  if (!payload || typeof payload !== "object") return null;
  const p = /** @type {Record<string, any>} */ (payload);
  const nested = p.skill && typeof p.skill === "object" ? p.skill.id : undefined;
  for (const candidate of [p.skill_id, nested, p.id]) {
    if (isSafeId(candidate)) return String(candidate);
  }
  return null;
}

// Import limits checked in the browser before the upload; the server checks
// size, file count, paths and contents again.
export const MAX_IMPORT_BYTES = 256 * 1024;

/**
 * Check the picked file before uploading it.
 * @param {{name?: string, size?: number} | null | undefined} file
 * @returns {string} an error message, or "" when the file may be sent
 */
export function importFileError(file) {
  if (!file) return "Pick a .zip file first.";
  const name = String(file.name || "");
  if (!/\.zip$/i.test(name)) return "The bundle must be a .zip file.";
  const size = Number(file.size || 0);
  if (size <= 0) return "The file is empty.";
  if (size > MAX_IMPORT_BYTES) return "The file is larger than 256 KB.";
  return "";
}

/**
 * The tool parameters typed in the edit form: a JSON object, or an error text.
 * @param {string} text
 * @returns {{params: Record<string, unknown>} | {error: string}}
 */
export function parseParams(text) {
  let value;
  try {
    value = JSON.parse(String(text || "").trim() || "{}");
  } catch {
    return { error: "Write the parameters as JSON, for example {\"balance_min_touches\": 3}." };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { error: "The parameters must be a JSON object of names and values." };
  }
  return { params: value };
}
