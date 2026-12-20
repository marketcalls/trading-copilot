// Image attachments in the chat composer: file picker, drag-and-drop on the
// chat panel, paste from the clipboard (several images at once), client-side
// pre-checks, upload with progress, thumbnails with caption and chart links.
//
// Flow: a file is checked here first (type from its magic bytes, never the
// declared MIME type; size, count, total and pixel limits mirrored from the
// server), then uploaded at once to POST /api/attachments, one request per
// file so each tile has its own progress bar and its own error. The server
// checks everything again and is the only authority: these checks only save
// the user a pointless upload. The thumbnail shown is the server's own
// (GET /attachments/{id}/thumb, authenticated, same origin): the page's CSP
// (img-src 'self') blocks blob: and data: URLs, so no local preview is made.
//
// Each tile carries an optional caption and links to symbol, exchange,
// timeframe and a date range, pre-filled from the chart on screen when the
// image is added. Edits are saved with PATCH /api/attachments/{id}; the
// message then sends only the attachment ids (POST /api/chat/{id}/messages
// {attachment_ids}). Removing a tile before sending deletes the upload.
//
// The pure helpers at the top have no DOM and are unit tested under node
// (tests/js/chat_attach.test.mjs); AttachTray below is the DOM part and is
// only constructed by chat.js.

export const UPLOAD_URL = "/api/attachments";
// GET: the server's upload_limits (app/api/routes/attachments.py), read only
// when the composer was rendered without its data attributes.
export const LIMITS_URL = "/api/attachments/limits";

/**
 * Fallback limits, used until the server's are known (data attributes on
 * the composer or GET /api/attachments/limits). Generous enough that the
 * server, which has the real numbers, decides in a borderline case.
 */
export const DEFAULT_LIMITS = Object.freeze({
  perFileMB: 10,
  perMessage: 6,
  totalMB: 30,
  maxPixels: 40_000_000,
});

/** Types the server accepts. HEIC is converted on the server if it can be. */
export const ACCEPTED_KINDS = Object.freeze(["png", "jpeg", "webp", "heic"]);

export const KIND_LABELS = Object.freeze({ png: "PNG", jpeg: "JPG", webp: "WEBP", heic: "HEIC" });

const MB = 1024 * 1024;

function positive(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

/**
 * Normalised limits from the server's JSON or the composer's data
 * attributes (both snake_case and camelCase names are read, as strings or
 * numbers). Anything missing or invalid falls back to DEFAULT_LIMITS.
 * @param {any} raw
 * @returns {{perFileMB: number, perMessage: number, totalMB: number, maxPixels: number}}
 */
export function readLimits(raw) {
  const src = raw && typeof raw === "object" ? (raw.upload_limits && typeof raw.upload_limits === "object" ? raw.upload_limits : raw) : {};
  const pick = (...keys) => {
    for (const k of keys) if (src[k] !== undefined && src[k] !== null && src[k] !== "") return src[k];
    return undefined;
  };
  return {
    perFileMB: positive(pick("max_file_mb", "per_file_mb", "perFileMB", "uploadPerFileMb"), DEFAULT_LIMITS.perFileMB),
    perMessage: Math.floor(positive(pick("max_files_per_message", "per_message", "perMessage", "uploadPerMessage"), DEFAULT_LIMITS.perMessage)),
    totalMB: positive(pick("max_total_mb", "total_mb", "totalMB", "uploadTotalMb"), DEFAULT_LIMITS.totalMB),
    maxPixels: Math.floor(positive(pick("max_pixels", "maxPixels", "uploadMaxPixels"), DEFAULT_LIMITS.maxPixels)),
  };
}

/**
 * The image type from the first bytes of a file, or null. Only the four
 * accepted kinds are recognised; GIF, SVG, PDF and everything else is null
 * whatever the file name or declared type says.
 * @param {Uint8Array | ArrayLike<number>} bytes at least the first 12 bytes
 * @returns {"png" | "jpeg" | "webp" | "heic" | null}
 */
export function sniffImageType(bytes) {
  const b = bytes || [];
  const at = (i) => (i < b.length ? b[i] : -1);
  const ascii = (start, end) => {
    let out = "";
    for (let i = start; i < end; i++) out += String.fromCharCode(at(i) & 0xff);
    return out;
  };
  if (at(0) === 0x89 && ascii(1, 4) === "PNG" && at(4) === 0x0d && at(5) === 0x0a && at(6) === 0x1a && at(7) === 0x0a) {
    return "png";
  }
  if (at(0) === 0xff && at(1) === 0xd8 && at(2) === 0xff) return "jpeg";
  if (ascii(0, 4) === "RIFF" && ascii(8, 12) === "WEBP") return "webp";
  // ISO base media: size(4) "ftyp" brand(4). HEIC and HEIF still images.
  if (ascii(4, 8) === "ftyp" && ["heic", "heix", "heim", "heis", "hevc", "hevx", "mif1", "msf1", "heif"].includes(ascii(8, 12))) {
    return "heic";
  }
  return null;
}

/** "2.4 MB", "830 KB", "512 B". */
export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "";
  if (n >= MB) return `${(n / MB).toFixed(n >= 10 * MB ? 0 : 1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${Math.round(n)} B`;
}

/**
 * A file name safe to show: control characters removed, bounded length,
 * no path. Shown with textContent only, so this is about layout.
 * @param {unknown} name
 */
export function displayName(name) {
  // eslint-disable-next-line no-control-regex
  const base = String(name ?? "").split(/[\\/]/).pop().replace(/[\u0000-\u001f\u007f-\u009f]+/g, "").trim();
  if (!base) return "image";
  return base.length > 60 ? `${base.slice(0, 40)}...${base.slice(-12)}` : base;
}

/**
 * Pre-check one file against the limits and what is already attached.
 * @param {{name?: string, size: number, kind: string | null, pixels?: number | null}} file
 *   `kind` from sniffImageType; `pixels` width * height when the browser
 *   could decode it (null for HEIC, which browsers mostly cannot)
 * @param {{count: number, totalBytes: number}} current files already in the tray
 * @param {{perFileMB: number, perMessage: number, totalMB: number, maxPixels: number}} limits
 * @returns {{ok: true} | {ok: false, code: string, message: string}}
 */
export function precheckFile(file, current, limits) {
  const name = displayName(file.name);
  if (current.count >= limits.perMessage) {
    return { ok: false, code: "too_many", message: `${name}: at most ${limits.perMessage} images per message.` };
  }
  if (!file.kind || !ACCEPTED_KINDS.includes(file.kind)) {
    return { ok: false, code: "bad_type", message: `${name}: not a PNG, JPG, WEBP or HEIC image.` };
  }
  const size = Number(file.size) || 0;
  if (size <= 0) return { ok: false, code: "empty", message: `${name}: the file is empty.` };
  if (size > limits.perFileMB * MB) {
    return { ok: false, code: "too_large", message: `${name}: ${formatBytes(size)} is over the ${limits.perFileMB} MB limit per image.` };
  }
  if (current.totalBytes + size > limits.totalMB * MB) {
    return { ok: false, code: "total_too_large", message: `${name}: the images of one message may add up to ${limits.totalMB} MB.` };
  }
  if (file.pixels && file.pixels > limits.maxPixels) {
    const mp = (limits.maxPixels / 1_000_000).toFixed(0);
    return { ok: false, code: "too_many_pixels", message: `${name}: the image is larger than ${mp} megapixels.` };
  }
  return { ok: true };
}

/**
 * Files on a clipboard or drop (DataTransfer-like). Browsers expose the
 * same pasted image both as an item and in `files`, so items win and
 * `files` is read only when there are no file items. Every file is
 * returned whatever its declared type: the magic-byte check (precheckFile)
 * decides, and a PDF or a text file gets the same clear refusal as in the
 * file picker instead of vanishing without a word.
 * @param {{items?: ArrayLike<any>, files?: ArrayLike<any>} | null | undefined} data
 * @returns {any[]}
 */
export function filesFromTransfer(data) {
  if (!data) return [];
  const out = [];
  const items = data.items ? Array.from(data.items) : [];
  for (const item of items) {
    if (!item || item.kind !== "file") continue;
    const file = typeof item.getAsFile === "function" ? item.getAsFile() : null;
    if (file) out.push(file);
  }
  if (out.length) return out;
  const files = data.files ? Array.from(data.files) : [];
  return files.filter(Boolean);
}

/**
 * True when a clipboard also carries text: then the text pastes normally
 * and the images are attached as well; with images only, the default paste
 * is suppressed (it would insert nothing useful).
 * @param {{types?: ArrayLike<string>} | null | undefined} data
 */
export function transferHasText(data) {
  const types = data && data.types ? Array.from(data.types) : [];
  return types.includes("text/plain") || types.includes("text/html");
}

/** True when a drag carries files (not text or a link being dragged). */
export function dragHasFiles(data) {
  const types = data && data.types ? Array.from(data.types) : [];
  return types.includes("Files");
}

/** A UTC epoch-seconds time as an IST calendar date (YYYY-MM-DD), or "". */
export function istDate(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return "";
  // Indian markets: dates are read in IST (UTC+5:30, no daylight saving).
  return new Date((n + 19_800) * 1000).toISOString().slice(0, 10);
}

/**
 * Chart links for a new attachment from the workspace context.
 * @param {{symbol?: string, exchange?: string, timeframe?: string, visible_range?: {from: number, to: number} | null} | null | undefined} ctx
 * @returns {{symbol: string, exchange: string, timeframe: string, range_from: string, range_to: string}}
 */
export function linksFromContext(ctx) {
  const c = ctx || {};
  const range = c.visible_range && typeof c.visible_range === "object" ? c.visible_range : null;
  return {
    symbol: String(c.symbol || "").trim().toUpperCase().slice(0, 64),
    exchange: String(c.exchange || "").trim().toUpperCase().slice(0, 16),
    timeframe: String(c.timeframe || "").trim().slice(0, 16),
    range_from: range ? istDate(range.from) : "",
    range_to: range ? istDate(range.to) : "",
  };
}

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

const IST_OFFSET_S = 19_800;
const DAY_S = 86_400;

/**
 * Epoch seconds of an IST calendar date (YYYY-MM-DD): its first second, or
 * with `endOfDay` its last one, so a one-day range is not empty.
 * @param {string} date
 * @param {boolean} [endOfDay]
 * @returns {number | null}
 */
export function istDateToEpoch(date, endOfDay = false) {
  if (!DATE_RE.test(String(date || ""))) return null;
  const ms = Date.parse(`${date}T00:00:00Z`);
  if (!Number.isFinite(ms)) return null;
  const start = ms / 1000 - IST_OFFSET_S;
  return endOfDay ? start + DAY_S - 1 : start;
}

/**
 * Caption and links as the server takes them (PATCH body, upload form
 * fields): trimmed, bounded, empty strings become null. Symbol and exchange
 * go together (the server refuses one without the other), so one without
 * the other clears both. The date range (YYYY-MM-DD in IST, as the date
 * inputs give it) becomes epoch seconds, from the start of the first day to
 * the end of the last; a reversed range is swapped.
 * @param {{caption?: string, symbol?: string, exchange?: string, timeframe?: string, range_from?: string, range_to?: string}} meta
 */
export function attachmentMeta(meta) {
  const m = meta || {};
  const text = (v, max) => {
    const s = String(v ?? "").trim().slice(0, max);
    return s || null;
  };
  let from = DATE_RE.test(String(m.range_from || "")) ? String(m.range_from) : null;
  let to = DATE_RE.test(String(m.range_to || "")) ? String(m.range_to) : null;
  if (from && to && from > to) [from, to] = [to, from];
  const symbol = text(m.symbol, 64);
  const exchange = text(m.exchange, 16);
  const paired = Boolean(symbol && exchange);
  return {
    caption: text(m.caption, 500),
    symbol: paired ? String(symbol).toUpperCase() : null,
    exchange: paired ? String(exchange).toUpperCase() : null,
    timeframe: text(m.timeframe, 16),
    range_from: from ? istDateToEpoch(from) : null,
    range_to: to ? istDateToEpoch(to, true) : null,
  };
}

/**
 * The multipart body of one upload: field "files" (the contract allows
 * several; one per request here for per-file progress) plus the caption
 * and links when set.
 * @param {Blob} file
 * @param {string} name
 * @param {object} meta
 * @param {typeof FormData} [FormDataImpl]
 */
export function buildUploadForm(file, name, meta, FormDataImpl = FormData) {
  const form = new FormDataImpl();
  form.append("files", file, name);
  const clean = attachmentMeta(meta);
  for (const [key, value] of Object.entries(clean)) {
    if (value !== null) form.append(key, String(value));
  }
  return form;
}

/**
 * One stored attachment from the API, or null. `url` and `thumb_url` are
 * accepted only as same-origin paths under /attachments/, so a hostile or
 * broken response cannot point an <img> anywhere else.
 * @param {any} raw
 */
export function readAttachment(raw) {
  if (!raw || typeof raw !== "object") return null;
  const id = raw.id ?? raw.attachment_id;
  if (id === undefined || id === null || id === "") return null;
  const sid = String(id);
  const enc = encodeURIComponent(sid);
  const safePath = (value, fallback) => {
    const v = typeof value === "string" ? value : "";
    return /^\/attachments\/[A-Za-z0-9._~%-]+\/(original|thumb|llm)$/.test(v) ? v : fallback;
  };
  const num = (v) => (Number.isFinite(Number(v)) && v !== null && v !== "" ? Number(v) : null);
  return {
    id: sid,
    url: safePath(raw.url, `/attachments/${enc}/original`),
    thumbUrl: safePath(raw.thumb_url, `/attachments/${enc}/thumb`),
    width: num(raw.width),
    height: num(raw.height),
    mime: typeof raw.mime === "string" ? raw.mime : "",
    bytes: num(raw.bytes),
    deduplicated: raw.deduplicated === true,
    sha256: typeof raw.sha256 === "string" && /^[0-9a-f]{64}$/.test(raw.sha256) ? raw.sha256 : "",
    caption: typeof raw.caption === "string" ? raw.caption : "",
  };
}

/**
 * The upload answer: a bare list, {attachments: [...]} or {items: [...]},
 * with per-file errors as {errors: [{filename, error|detail|message}]} or
 * list entries carrying an error instead of an id.
 * @param {any} body
 * @returns {{items: ReturnType<typeof readAttachment>[], errors: string[]}}
 */
export function readUploadResponse(body) {
  const list = Array.isArray(body) ? body : body && Array.isArray(body.attachments) ? body.attachments : body && Array.isArray(body.items) ? body.items : [];
  const items = [];
  const errors = [];
  const errorText = (e) => {
    if (typeof e === "string") return e;
    if (!e || typeof e !== "object") return "";
    const msg = e.error ?? e.detail ?? e.message ?? "";
    const text = typeof msg === "string" ? msg : msg && typeof msg.message === "string" ? msg.message : "";
    const file = e.filename ?? e.name ?? "";
    return file && text ? `${displayName(file)}: ${text}` : text;
  };
  for (const entry of list) {
    const item = readAttachment(entry);
    if (item) items.push(item);
    else if (entry && (entry.error || entry.detail)) errors.push(errorText(entry));
  }
  if (body && Array.isArray(body.errors)) for (const e of body.errors) errors.push(errorText(e));
  if (!list.length && body && !Array.isArray(body) && (typeof body.detail === "string" || typeof body.error === "string")) {
    errors.push(String(body.detail ?? body.error));
  }
  return { items, errors: errors.filter(Boolean) };
}

/**
 * The message body for POST /api/chat/{session_id}/messages: the text (or
 * a short stand-in when only images were attached), the chart, and the
 * attachment ids in tray order, without duplicates.
 * @param {{text: string, chart: object, attachmentIds?: string[]}} input
 */
export function buildMessageBody(input) {
  const ids = [];
  for (const id of input.attachmentIds || []) {
    const s = String(id);
    if (s && !ids.includes(s)) ids.push(s);
  }
  const typed = String(input.text || "").trim();
  // Images without typed text are sent with empty text: the server accepts
  // it and gives the model its own "see the attached images" line, so no
  // invented words end up in the chat history or a lesson's explanation.
  const body = { text: typed, chart: input.chart };
  if (ids.length) body.attachment_ids = ids;
  return body;
}

// --- DOM ---------------------------------------------------------------------

function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

/** First bytes of a file, for the magic-byte check. */
async function headBytes(file) {
  const buffer = await file.slice(0, 16).arrayBuffer();
  return new Uint8Array(buffer);
}

/** Width * height when the browser can decode the image, else null. */
async function pixelCount(file) {
  if (typeof createImageBitmap !== "function") return null;
  try {
    // createImageBitmap decodes without a URL, so CSP is not involved.
    const bitmap = await createImageBitmap(file);
    const pixels = bitmap.width * bitmap.height;
    bitmap.close();
    return pixels;
  } catch {
    return null;
  }
}

/**
 * POST one file with upload progress. fetch() cannot report upload
 * progress, so this is the one XMLHttpRequest in the chat.
 * @returns {Promise<{status: number, body: any}>}
 */
function sendUpload(form, onProgress, signal) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", UPLOAD_URL);
    xhr.withCredentials = true;
    xhr.responseType = "text";
    xhr.setRequestHeader("Accept", "application/json");
    xhr.setRequestHeader("X-CSRF-Token", csrfToken());
    xhr.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) onProgress(event.loaded, event.total);
    });
    xhr.addEventListener("load", () => {
      let body = null;
      try {
        body = JSON.parse(xhr.responseText || "null");
      } catch {
        body = null;
      }
      resolve({ status: xhr.status, body });
    });
    xhr.addEventListener("error", () => reject(new Error("network error")));
    xhr.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    if (signal) signal.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(form);
  });
}

async function apiJSON(method, url, body) {
  const headers = { Accept: "application/json", "X-CSRF-Token": csrfToken() };
  const init = { method, credentials: "same-origin", headers, cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const response = await fetch(url, init);
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  return { ok: response.ok, status: response.status, data };
}

function slot(root, name) {
  return /** @type {HTMLElement} */ (root.querySelector(`[data-slot="${name}"]`));
}

let tileSeq = 0;

/**
 * The composer's attachment tray. Elements (all in partials/chat/_panel.html):
 * the attach button, the hidden file input, the drop zone overlay, the
 * thumbnails strip, the tray note, and the tile template.
 */
export class AttachTray {
  /**
   * @param {{
   *   root: HTMLElement, form: HTMLElement, input: HTMLTextAreaElement,
   *   getContext: () => any, getModel: () => any, status: (text: string) => void,
   *   onChange?: () => void,
   * }} options
   */
  constructor(options) {
    this.root = options.root;
    this.form = options.form;
    this.input = options.input;
    this.getContext = options.getContext;
    this.getModel = options.getModel;
    this.status = options.status;
    this.onChange = options.onChange || (() => {});
    this.button = /** @type {HTMLButtonElement | null} */ (document.getElementById("chat-attach"));
    this.fileInput = /** @type {HTMLInputElement | null} */ (document.getElementById("chat-file"));
    this.strip = document.getElementById("chat-attachments");
    this.note = document.getElementById("chat-attach-note");
    this.dropZone = document.getElementById("chat-drop");
    this.limits = readLimits(this.form.dataset);
    // The page rendered the stored limits: no request needed (and none that
    // could 404 into the console on a server without the limits route).
    this.limitsLoaded = Boolean(this.form.dataset.uploadPerMessage);
    /** @type {{key: string, el: HTMLElement, file: File | null, name: string, size: number, id: string | null, sha256: string, state: string, controller: AbortController | null, saveTimer: number, saving: Promise<boolean> | null}[]} */
    this.tiles = [];
    this.dragDepth = 0;
    /** @type {Promise<void>} */
    this.uploadChain = Promise.resolve();
  }

  start() {
    if (!this.strip || !this.fileInput) return;
    this.button?.addEventListener("click", () => {
      void this.loadLimits();
      this.fileInput?.click();
    });
    this.fileInput.addEventListener("change", () => {
      const files = Array.from(this.fileInput?.files || []);
      if (this.fileInput) this.fileInput.value = "";
      void this.addFiles(files);
    });
    this.input.addEventListener("paste", (event) => this.onPaste(event));
    this.root.addEventListener("dragenter", (event) => this.onDragEnter(event));
    this.root.addEventListener("dragover", (event) => this.onDragOver(event));
    this.root.addEventListener("dragleave", () => this.onDragLeave());
    this.root.addEventListener("drop", (event) => this.onDrop(event));
    this.strip.addEventListener("click", (event) => this.onStripClick(event));
    this.strip.addEventListener("input", (event) => this.onStripInput(event));
    this.strip.addEventListener("change", (event) => this.onStripInput(event));
    this.render();
  }

  /** Server limits, once per page; the data attributes or defaults until then. */
  async loadLimits() {
    if (this.limitsLoaded) return;
    this.limitsLoaded = true;
    try {
      const response = await fetch(LIMITS_URL, { credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-store" });
      if (response.ok) this.limits = readLimits(await response.json());
    } catch {
      // Keep the composer's limits; the server checks again on upload.
    }
  }

  // --- input sources -------------------------------------------------------

  onPaste(event) {
    const data = event.clipboardData;
    const files = filesFromTransfer(data);
    if (!files.length) return;
    if (!transferHasText(data)) event.preventDefault();
    void this.addFiles(files);
  }

  onDragEnter(event) {
    if (!dragHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    this.dragDepth += 1;
    this.showDrop(true);
  }

  onDragOver(event) {
    if (!dragHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
  }

  onDragLeave() {
    if (this.dragDepth === 0) return;
    this.dragDepth -= 1;
    if (this.dragDepth === 0) this.showDrop(false);
  }

  onDrop(event) {
    if (!dragHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    this.dragDepth = 0;
    this.showDrop(false);
    void this.addFiles(filesFromTransfer(event.dataTransfer));
  }

  showDrop(show) {
    if (this.dropZone) this.dropZone.hidden = !show;
    this.root.classList.toggle("chat-dragging", show);
  }

  // --- adding and uploading -------------------------------------------------

  /** @param {File[]} files */
  async addFiles(files) {
    if (!files.length || !this.strip) return;
    await this.loadLimits();
    if (this.note) this.note.dataset.kind = "";
    const problems = [];
    for (const file of files) {
      const kind = sniffImageType(await headBytes(file));
      const pixels = kind && kind !== "heic" ? await pixelCount(file) : null;
      const check = precheckFile({ name: file.name, size: file.size, kind, pixels }, this.usage(), this.limits);
      if (!check.ok) {
        problems.push(check.message);
        continue;
      }
      const ext = kind === "jpeg" ? "jpg" : kind;
      const name = file.name && file.name !== "image.png" ? displayName(file.name) : `pasted-image.${ext}`;
      const tile = this.addTile(file, name, file.size);
      // One upload at a time, in tray order: the server lists a message's
      // images in upload order, so this keeps the order the user sees.
      this.uploadChain = this.uploadChain.then(() => this.upload(tile));
    }
    this.render();
    this.showProblems(problems);
  }

  /** Files in the tray that count against the limits. */
  usage() {
    const live = this.tiles.filter((t) => t.state !== "error");
    return { count: live.length, totalBytes: live.reduce((n, t) => n + (t.size || 0), 0) };
  }

  addTile(file, name, size) {
    const tpl = /** @type {HTMLTemplateElement | null} */ (document.getElementById("chat-tpl-attachment"));
    if (!tpl || !tpl.content.firstElementChild) throw new Error("missing template chat-tpl-attachment");
    const el = /** @type {HTMLElement} */ (tpl.content.firstElementChild.cloneNode(true));
    tileSeq += 1;
    const key = `att${tileSeq}`;
    el.dataset.key = key;
    slot(el, "name").textContent = name;
    slot(el, "size").textContent = formatBytes(size);
    const links = linksFromContext(this.getContext());
    for (const [field, value] of Object.entries(links)) {
      const box = /** @type {HTMLInputElement | null} */ (el.querySelector(`[data-field="${field}"]`));
      if (box) box.value = value;
    }
    // Labels need unique ids per tile for their "for" attribute.
    for (const box of el.querySelectorAll("[data-field]")) {
      const id = `${key}-${box.getAttribute("data-field")}`;
      box.id = id;
      el.querySelector(`[data-label-for="${box.getAttribute("data-field")}"]`)?.setAttribute("for", id);
    }
    const tile = { key, el, file, name, size, id: null, sha256: "", state: "uploading", controller: null, saveTimer: 0, saving: null };
    this.tiles.push(tile);
    this.strip?.append(el);
    this.setTileState(tile, "uploading");
    return tile;
  }

  metaOf(tile) {
    const value = (field) => {
      const box = /** @type {HTMLInputElement | null} */ (tile.el.querySelector(`[data-field="${field}"]`));
      return box ? box.value : "";
    };
    return {
      caption: value("caption"),
      symbol: value("symbol"),
      exchange: value("exchange"),
      timeframe: value("timeframe"),
      range_from: value("range_from"),
      range_to: value("range_to"),
    };
  }

  async upload(tile) {
    // Removed while it waited for the uploads before it.
    if (!this.tiles.includes(tile)) return;
    tile.controller = new AbortController();
    const progress = /** @type {HTMLProgressElement} */ (slot(tile.el, "progress"));
    try {
      const form = buildUploadForm(tile.file, tile.name, this.metaOf(tile));
      const { status, body } = await sendUpload(
        form,
        (loaded, total) => {
          progress.max = total;
          progress.value = loaded;
        },
        tile.controller.signal,
      );
      if (!this.tiles.includes(tile)) return;
      const result = readUploadResponse(body);
      if (status < 200 || status >= 300 || !result.items.length) {
        const message = result.errors[0] || (body && typeof body.detail === "string" ? body.detail : `Upload failed (${status}).`);
        this.failTile(tile, message);
        return;
      }
      const item = result.items[0];
      // Every upload is a new row with a new id (dedupe shares only the
      // files), so the same image is recognised by its sha256.
      const duplicate = item.sha256 ? this.tiles.find((t) => t !== tile && t.sha256 === item.sha256) : null;
      tile.id = item.id;
      if (duplicate) {
        // Sending it twice would show the model the same picture twice.
        this.removeTile(tile, { deleteOnServer: true });
        this.status(`${tile.name} is already attached.`);
        return;
      }
      tile.sha256 = item.sha256;
      tile.file = null;
      tile.el.dataset.attachmentId = item.id;
      const img = /** @type {HTMLImageElement} */ (slot(tile.el, "thumb"));
      img.src = item.thumbUrl;
      img.alt = item.caption || tile.name;
      const zoom = slot(tile.el, "zoom");
      zoom.dataset.lightbox = item.url;
      zoom.dataset.lightboxCaption = item.caption || tile.name;
      zoom.dataset.lightboxGroup = "composer";
      if (item.width && item.height) slot(tile.el, "size").textContent = `${item.width} x ${item.height}, ${formatBytes(item.bytes ?? tile.size)}`;
      this.setTileState(tile, "ready");
      // Caption or links typed while the upload ran are saved now.
      if (tile.el.dataset.dirty === "1") this.scheduleSave(tile, 0);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (this.tiles.includes(tile)) this.failTile(tile, `${tile.name}: upload failed (${String((err && err.message) || err)}).`);
    } finally {
      tile.controller = null;
      this.render();
    }
  }

  failTile(tile, message) {
    tile.file = null;
    slot(tile.el, "error").textContent = message;
    this.setTileState(tile, "error");
    this.status(message);
  }

  setTileState(tile, state) {
    tile.state = state;
    tile.el.dataset.state = state;
    slot(tile.el, "progress").hidden = state !== "uploading";
    slot(tile.el, "error").hidden = state !== "error";
    slot(tile.el, "zoom").hidden = state !== "ready";
    slot(tile.el, "details").hidden = state !== "ready";
    this.onChange();
  }

  // --- caption and links -----------------------------------------------------

  onStripInput(event) {
    const target = event.target instanceof HTMLElement ? event.target : null;
    if (!target || !target.hasAttribute("data-field")) return;
    const tile = this.tileOf(target);
    if (!tile) return;
    tile.el.dataset.dirty = "1";
    if (tile.state === "ready") this.scheduleSave(tile, event.type === "change" ? 0 : 600);
  }

  scheduleSave(tile, delay) {
    window.clearTimeout(tile.saveTimer);
    tile.saveTimer = window.setTimeout(() => {
      tile.saveTimer = 0;
      tile.saving = this.save(tile);
    }, delay);
  }

  /**
   * Save the tile's caption and links. The caption goes in its own PATCH,
   * so a bad link (an unknown exchange) can never lose the caption with it.
   * @returns {Promise<boolean>} true when everything was stored
   */
  async save(tile) {
    if (!tile.id) return true;
    tile.el.dataset.dirty = "0";
    const meta = attachmentMeta(this.metaOf(tile));
    const { caption, ...links } = meta;
    const url = `${UPLOAD_URL}/${encodeURIComponent(tile.id)}`;
    const problems = [];
    for (const [what, body] of [["Caption", { caption }], ["Chart links", links]]) {
      try {
        const res = await apiJSON("PATCH", url, body);
        if (!res.ok) {
          const detail = res.data && typeof res.data.detail === "string" ? res.data.detail : `error ${res.status}`;
          problems.push(`${what} not saved: ${detail}`);
        } else if (what === "Caption") {
          slot(tile.el, "zoom").dataset.lightboxCaption = caption || tile.name;
        }
      } catch (err) {
        problems.push(`${what} not saved: ${String((err && err.message) || err)}`);
      }
    }
    this.showTileProblem(tile, problems.join(" "));
    if (problems.length) {
      tile.el.dataset.dirty = "1";
      this.status(`${tile.name}: ${problems.join(" ")}`);
      return false;
    }
    return true;
  }

  /** A visible error on a ready tile (or none), without changing its state. */
  showTileProblem(tile, message) {
    const box = slot(tile.el, "error");
    box.textContent = message;
    box.hidden = !message;
  }

  // --- removing ---------------------------------------------------------------

  onStripClick(event) {
    const target = event.target instanceof Element ? event.target : null;
    const remove = target ? target.closest("[data-attach-remove]") : null;
    if (!remove) return;
    const tile = this.tileOf(remove);
    if (tile) {
      this.removeTile(tile, { deleteOnServer: true });
      this.status(`${tile.name} removed.`);
      this.input.focus();
    }
  }

  tileOf(el) {
    const host = el.closest("[data-key]");
    const key = host ? host.getAttribute("data-key") : null;
    return this.tiles.find((t) => t.key === key) || null;
  }

  removeTile(tile, { deleteOnServer }) {
    tile.controller?.abort();
    window.clearTimeout(tile.saveTimer);
    this.tiles = this.tiles.filter((t) => t !== tile);
    tile.el.remove();
    if (deleteOnServer && tile.id) {
      // Not yet sent, so the server may delete it; a failure only leaves an
      // unsent upload behind, which is not shown anywhere.
      void apiJSON("DELETE", `${UPLOAD_URL}/${encodeURIComponent(tile.id)}`).catch(() => {});
    }
    this.render();
  }

  // --- the message ------------------------------------------------------------

  /** Uploads still running. */
  pending() {
    return this.tiles.filter((t) => t.state === "uploading").length;
  }

  /** Uploaded attachments in tray order, with what the user bubble shows. */
  ready() {
    return this.tiles
      .filter((t) => t.state === "ready" && t.id)
      .map((t) => {
        const meta = this.metaOf(t);
        return {
          id: /** @type {string} */ (t.id),
          name: t.name,
          caption: meta.caption.trim(),
          thumbUrl: /** @type {HTMLImageElement} */ (slot(t.el, "thumb")).getAttribute("src") || "",
          url: slot(t.el, "zoom").dataset.lightbox || "",
        };
      });
  }

  /**
   * Save any caption or link edit that is still waiting, before sending.
   * @returns {Promise<boolean>} false when an edit could not be stored: the
   *   message must not go out with a caption the server and the model never got
   */
  async flush() {
    const waits = [];
    for (const tile of this.tiles) {
      if (tile.saveTimer || (tile.id && tile.el.dataset.dirty === "1")) {
        window.clearTimeout(tile.saveTimer);
        tile.saveTimer = 0;
        tile.saving = this.save(tile);
      }
      if (tile.saving) waits.push(tile.saving);
    }
    const results = await Promise.allSettled(waits);
    return results.every((r) => r.status === "fulfilled" && r.value === true);
  }

  /** After a send: the tiles leave the tray (the uploads now belong to the message). */
  clearSent() {
    for (const tile of this.tiles.filter((t) => t.state !== "uploading")) {
      window.clearTimeout(tile.saveTimer);
      tile.el.remove();
    }
    this.tiles = this.tiles.filter((t) => t.state === "uploading");
    this.render();
  }

  showProblems(problems) {
    if (!problems.length) return;
    this.status(problems.join(" "));
    if (this.note) {
      this.note.textContent = problems.join(" ");
      this.note.dataset.kind = "error";
      this.note.hidden = false;
    }
  }

  /** Strip visibility and the note under it (limits, or the no-vision hint). */
  render() {
    if (!this.strip) return;
    this.strip.hidden = this.tiles.length === 0;
    if (!this.note) return;
    if (this.note.dataset.kind === "error" && this.tiles.length) return;
    this.note.dataset.kind = "";
    if (!this.tiles.length) {
      this.note.textContent = "";
      this.note.hidden = true;
      return;
    }
    this.note.hidden = false;
    const model = this.getModel();
    const used = this.usage();
    let text = `${used.count} of ${this.limits.perMessage} images, ${formatBytes(used.totalBytes)} of ${this.limits.totalMB} MB.`;
    if (model && model.vision === false) {
      text += ` ${model.slug || "This model"} cannot see images: they are saved with the message and you can switch to a vision model.`;
    }
    this.note.textContent = text;
  }
}
