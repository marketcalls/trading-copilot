// JSON helpers for the workspace: same-origin credentials, the CSRF header on
// every unsafe method (the server's CSRFMiddleware reads X-CSRF-Token), and an
// error type that keeps the HTTP status and the parsed body so callers can
// react to 409 version conflicts with the server's current copy.

export class ApiError extends Error {
  /**
   * @param {string} message
   * @param {number} status
   * @param {unknown} body
   */
  constructor(message, status, body) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

/**
 * Build a query string, skipping null and undefined values.
 * @param {Record<string, unknown>} params
 */
export function query(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") {
      search.set(key, String(value));
    }
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function parseBody(response) {
  const type = response.headers.get("content-type") || "";
  if (type.includes("application/json")) {
    try {
      return await response.json();
    } catch {
      return null;
    }
  }
  return null;
}

function errorMessage(body, response) {
  if (body && typeof body === "object") {
    const detail = /** @type {any} */ (body).detail ?? /** @type {any} */ (body).error;
    if (typeof detail === "string") return detail;
    if (detail && typeof detail.message === "string") return detail.message;
  }
  return `${response.status} ${response.statusText}`.trim();
}

/**
 * @param {string} method
 * @param {string} url
 * @param {unknown} [body]
 * @param {{signal?: AbortSignal}} [options]
 */
export async function request(method, url, body, options = {}) {
  const headers = new Headers({ Accept: "application/json" });
  const init = { method, credentials: "same-origin", headers, signal: options.signal };
  if (method !== "GET" && method !== "HEAD") {
    headers.set("X-CSRF-Token", csrfToken());
  }
  if (body !== undefined) {
    headers.set("Content-Type", "application/json");
    init.body = JSON.stringify(body);
  }
  const response = await fetch(url, init);
  const parsed = await parseBody(response);
  if (!response.ok) {
    throw new ApiError(errorMessage(parsed, response), response.status, parsed);
  }
  return { data: parsed, headers: response.headers };
}

export async function getJSON(url, options) {
  return (await request("GET", url, undefined, options)).data;
}

export async function postJSON(url, body) {
  return (await request("POST", url, body)).data;
}

export async function putJSON(url, body) {
  return (await request("PUT", url, body)).data;
}

export async function deleteJSON(url) {
  return (await request("DELETE", url)).data;
}
