// JSON calls of the Learning page: same-origin credentials, the CSRF header
// on every unsafe method, and the server's "detail" text as the error message.
// The fetch implementation is injectable so the module is unit tested under
// node (tests/js/learning_api.test.mjs).

export class ApiError extends Error {
  /**
   * @param {string} message
   * @param {number} status
   */
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function csrfToken() {
  if (typeof document === "undefined") return "";
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

/**
 * Human text for a failed call. A 403 about CSRF means the tab is stale.
 * @param {number} status
 * @param {unknown} body
 */
export function errorMessage(status, body) {
  let detail = "";
  if (body && typeof body === "object") {
    const d = /** @type {Record<string, unknown>} */ (body).detail;
    if (typeof d === "string") detail = d;
    else if (Array.isArray(d) && d.length && d[0] && typeof d[0].msg === "string") detail = d[0].msg;
    else if (d && typeof d === "object" && typeof d.message === "string") detail = d.message;
  } else if (typeof body === "string" && body.length < 300) {
    detail = body;
  }
  if (status === 403 && /csrf/i.test(detail)) return "The page is out of date. Reload it and try again.";
  if (status === 401) return "Your session ended. Log in again.";
  if (status === 404) return detail || "It no longer exists. Reload the page.";
  if (status === 409) return detail || "It was already decided. Reload the page.";
  return detail || `Request failed (${status}).`;
}

/**
 * @param {string} url
 * @param {{method?: string, body?: unknown, fetchImpl?: typeof fetch, token?: string}} [options]
 * @returns {Promise<unknown>}
 */
export async function requestJson(url, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const fetchImpl = options.fetchImpl || globalThis.fetch.bind(globalThis);
  /** @type {Record<string, string>} */
  const headers = { Accept: "application/json" };
  if (method !== "GET" && method !== "HEAD") headers["X-CSRF-Token"] = options.token ?? csrfToken();
  /** @type {RequestInit} */
  const init = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetchImpl(url, init);
  const type = response.headers.get("content-type") || "";
  let payload = null;
  if (response.status !== 204) {
    try {
      payload = type.includes("application/json") ? await response.json() : await response.text();
    } catch {
      payload = null;
    }
  }
  if (!response.ok) throw new ApiError(errorMessage(response.status, payload), response.status);
  return payload;
}

/** Ids reach URLs only after this check: no slashes, dots or query parts. */
export function safeId(value) {
  const id = String(value ?? "");
  if (!/^[A-Za-z0-9_-]{1,80}$/.test(id)) throw new ApiError("Invalid id.", 400);
  return encodeURIComponent(id);
}

export const endpoints = Object.freeze({
  approve: (id) => `/api/learning/proposals/${safeId(id)}/approve`,
  editApprove: (id) => `/api/learning/proposals/${safeId(id)}/edit-approve`,
  reject: (id) => `/api/learning/proposals/${safeId(id)}/reject`,
  undo: (id) => `/api/learning/proposals/${safeId(id)}/undo`,
  toSkill: (id) => `/api/learning/proposals/${safeId(id)}/to-skill`,
  bestPractice: (id) => `/api/learning/best-practices/${safeId(id)}`,
  bestPracticeToggle: (id, on) => `/api/learning/best-practices/${safeId(id)}/${on ? "enable" : "disable"}`,
  memory: (id) => `/api/learning/memories/${safeId(id)}`,
  reflect: () => "/api/learning/reflect",
  runs: () => "/api/learning/runs",
  run: (id) => `/api/learning/runs/${safeId(id)}`,
  stopRun: (id) => `/api/learning/runs/${safeId(id)}/stop`,
  proposalCard: (id) => `/learning/partials/proposals/${safeId(id)}`,
});
