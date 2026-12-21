// Analyst chat panel (templates/partials/chat/_panel.html).
//
// One turn: the text, the chart the user is looking at (symbol, exchange,
// timeframe, visible range, from the workspace page) and, for a vision
// model only, a chart image are POSTed to /api/chat/{session_id}/messages.
// The answer streams back as server-sent events (contract in sse.js and the
// Phase 5 notes): start, delta, tool_start, tool_end, block, annotations,
// warning, done, error. Text is rendered through render.js (escape first)
// and the allow-list in sanitize.js; nothing is put in with innerHTML.
//
// Proposed drawings refresh the charts and the annotation panel through
// "copilot:annotations-changed"; 'chart_changed' (the agent cleared its
// proposals, or pinned or removed an indicator) raises the same event or
// "copilot:indicators-changed"; "Open in workspace" on a chart block raises
// "copilot:open-in-workspace" for the workspace module to load.
//
// Phase 6: image attachments (attach.js: picker, drag-and-drop, paste,
// upload, captions and chart links) are sent as attachment_ids; the
// 'attachments' event says whether they reached the model, a no_vision
// warning offers a one-click "Switch to <model>" and then "Send again",
// and a 'lesson' event shows the lesson the turn saved with its editable
// title. Teach mode (teach.js) is a per-chat toggle with a banner. The
// persona picker (../personas/picker.js) chooses the chat's persona.
// Thumbnails open in the lightbox (lightbox.js).
//
// Accessibility: while an answer streams its article is aria-busy, so a
// screen reader announces it once when it is complete instead of re-reading
// the growing text on every frame; the status line says "Answer complete".

import { announceAnnotationsChanged, announceIndicatorsChanged } from "../workspace/dom.js";
import { destroyChartsIn, loadBlock, openInWorkspaceDetail } from "./blocks.js";
import {
  agentLabel,
  errorLink,
  formatLatency,
  formatUsage,
  modelLabel,
  readMessages,
  readModel,
  readSessionId,
  readSessions,
  rejectedText,
  summarizeArgs,
  visionLabel,
  warningLink,
} from "./format.js";
import { AttachTray, buildMessageBody, readAttachment } from "./attach.js";
import { startLightbox } from "./lightbox.js";
import {
  ADVICE_NOTE,
  attachmentsStatusText,
  briefToMarkdown,
  lessonApiUrl,
  lessonText,
  lessonUrl,
  readAttachmentsEvent,
  readLessonEvent,
  readNoVision,
  renderAnswer,
  reflectionAnswer,
  renderMarkdown,
  switchBody,
} from "./render.js";
import { MARKDOWN_POLICY, setSanitizedHtml } from "./sanitize.js";
import { StreamError, postSSE } from "./sse.js";
import { snapshotForTurn, workspaceContext } from "./snapshot.js";
import { TeachToggle, readTeachMode } from "./teach.js";
import { PersonaPicker, readSessionPersona } from "../personas/picker.js";

const API = "/api/chat";
const SESSION_KEY = "copilot.chat.session";
const MODEL_KEY = "copilot.chat.model";
/** After Stop, how long the server gets to end the stream before we cut it. */
const STOP_GRACE_MS = 4000;
/** Pixels from the bottom within which the log keeps following new text. */
const STICKY_PX = 48;
/** How often a chat with an answer still being written is polled. */
const STREAMING_POLL_MS = 2500;
/** Polls before giving up on an answer that never finishes (about 10 min). */
const STREAMING_POLL_LIMIT = 240;

function byId(id) {
  return document.getElementById(id);
}

function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

async function apiJSON(method, url, body) {
  const headers = { Accept: "application/json" };
  const init = { method, credentials: "same-origin", headers, cache: "no-store" };
  if (method !== "GET") headers["X-CSRF-Token"] = csrfToken();
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const response = await fetch(url, init);
  let data = null;
  if ((response.headers.get("content-type") || "").includes("application/json")) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }
  if (!response.ok) {
    const detail = data && (data.detail ?? data.error ?? data.text);
    const message = typeof detail === "string" ? detail : detail && detail.message ? detail.message : `${response.status} ${response.statusText}`.trim();
    throw new StreamError(message, response.status, data);
  }
  return data;
}

function readStored(storage, key) {
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function writeStored(storage, key, value) {
  try {
    if (value === null) storage.removeItem(key);
    else storage.setItem(key, value);
  } catch {
    // Private mode or storage full: the panel still works for this page.
  }
}

/** Clone a <template> by id and return its first element. */
function cloneTemplate(id) {
  const tpl = byId(id);
  if (!(tpl instanceof HTMLTemplateElement)) throw new Error(`missing template ${id}`);
  const node = tpl.content.firstElementChild;
  if (!node) throw new Error(`empty template ${id}`);
  return /** @type {HTMLElement} */ (node.cloneNode(true));
}

function slot(root, name) {
  return /** @type {HTMLElement} */ (root.querySelector(`[data-slot="${name}"]`));
}

/** One assistant message on screen and the state of its stream. */
class AssistantView {
  /** @param {ChatPanel} panel */
  constructor(panel) {
    this.panel = panel;
    this.el = cloneTemplate("chat-tpl-assistant");
    this.text = "";
    this.tools = new Map();
    this.renderPending = false;
    this.finished = false;
    this.stateText = null;
    // The server's parsed confidence once known ('done' or the stored brief);
    // undefined while streaming, when the chip is a local preview.
    this.confidence = undefined;
    // The message this answer replies to (text, images, the user bubble),
    // for the attachment state line and "Send again" after a model switch.
    this.turn = /** @type {{text: string, attachments: any[], userEl: HTMLElement} | null} */ (null);
    // Busy until finish(): the live region announces the answer once.
    this.el.setAttribute("aria-busy", "true");
    slot(this.el, "advice").textContent = ADVICE_NOTE;
  }

  setState(text) {
    // Set only on a change: rewriting the same status text on every delta
    // makes screen readers announce it again and again.
    if (text === this.stateText) return;
    this.stateText = text;
    slot(this.el, "state").textContent = text;
  }

  /** Name the agent that wrote this answer ("Research" when the Research agent did). */
  setAgent(agent) {
    const label = agentLabel(agent);
    slot(this.el, "role").textContent = label;
    this.el.setAttribute("aria-label", label);
    this.el.dataset.agent = label === "Analyst" ? "analyst" : String(agent);
  }

  setModel(model) {
    const badge = slot(this.el, "model");
    const label = modelLabel(model);
    badge.hidden = !label;
    badge.textContent = label;
    badge.title = label ? `${label} (${visionLabel(model)})` : "";
  }

  appendText(delta) {
    this.text += delta;
    if (this.renderPending) return;
    this.renderPending = true;
    // One render per frame however fast the deltas come.
    requestAnimationFrame(() => {
      this.renderPending = false;
      this.renderText();
    });
  }

  renderText(text = this.text) {
    const body = slot(this.el, "body");
    const stick = this.panel.nearBottom();
    const options = this.confidence === undefined ? {} : { confidence: this.confidence };
    setSanitizedHtml(body, renderAnswer(text, options), MARKDOWN_POLICY);
    if (stick) this.panel.scrollToBottom();
  }

  toolStart(ev) {
    const row = cloneTemplate("chat-tpl-tool");
    const id = String(ev.call_id || `call_${this.tools.size + 1}`);
    row.dataset.callId = id;
    row.classList.add("chat-tool-running");
    slot(row, "name").textContent = String(ev.name || "tool");
    const args = summarizeArgs(ev.args_summary ?? ev.args ?? "");
    slot(row, "short").textContent = args;
    slot(row, "args").textContent = args || "(none)";
    slot(this.el, "tools").append(row);
    this.tools.set(id, row);
    this.panel.status(`Running ${String(ev.name || "tool")}`);
    return row;
  }

  toolEnd(ev) {
    const id = String(ev.call_id || "");
    const row = this.tools.get(id) || this.toolStart(ev);
    const ok = ev.ok !== false;
    row.classList.remove("chat-tool-running");
    row.classList.add(ok ? "chat-tool-ok" : "chat-tool-failed");
    slot(row, "state").textContent = ok ? "done" : "failed";
    const summary = String(ev.summary || (ok ? "Done." : "Failed."));
    if (ev.result_id) {
      row.dataset.resultId = String(ev.result_id);
      slot(row, "short").textContent = `${String(ev.result_id)}: ${summary}`.slice(0, 160);
    } else {
      slot(row, "short").textContent = summary.slice(0, 160);
    }
    slot(row, "result").textContent = ev.result_id ? `${String(ev.result_id)}: ${summary}` : summary;
  }

  addBlock(ev) {
    const container = document.createElement("div");
    slot(this.el, "blocks").append(container);
    void loadBlock(container, ev, { signal: this.panel.logAbort.signal }).then((shown) => {
      if (shown && this.panel.nearBottom()) this.panel.scrollToBottom();
    });
  }

  annotations(ev) {
    const created = Array.isArray(ev.created) ? ev.created : [];
    const rejected = Array.isArray(ev.rejected) ? ev.rejected : [];
    if (!created.length && !rejected.length) return;
    const box = slot(this.el, "drawings");
    box.hidden = false;
    const line = document.createElement("p");
    const parts = [];
    if (created.length) parts.push(`${created.length} drawing${created.length === 1 ? "" : "s"} proposed on the chart`);
    if (rejected.length) parts.push(`${rejected.length} refused`);
    line.textContent = `${parts.join(", ")}.`;
    box.append(line);
    if (created.length) {
      const hint = document.createElement("p");
      hint.className = "muted";
      hint.textContent = "Review them in the Annotations panel: accept, drag to correct, or reject.";
      box.append(hint);
    }
    if (rejected.length) {
      const list = document.createElement("ul");
      for (const r of rejected.slice(0, 5)) {
        const li = document.createElement("li");
        li.textContent = rejectedText(r).slice(0, 240);
        list.append(li);
      }
      box.append(list);
    }
  }

  warning(ev, kind = "warning") {
    const el = kind === "warning" && String(ev.code || "") === "no_vision" ? this.panel.noVisionCallout(ev, this) : this.panel.callout(ev, kind);
    slot(this.el, "warnings").append(el);
  }

  /** A lesson this turn saved or updated: one row per lesson id. */
  lesson(data) {
    const lesson = readLessonEvent(data);
    if (!lesson) return;
    const box = slot(this.el, "lessons");
    box.hidden = false;
    let row = /** @type {HTMLElement | null} */ (Array.from(box.children).find((c) => /** @type {HTMLElement} */ (c).dataset.lessonId === lesson.id) || null);
    if (!row) {
      row = cloneTemplate("chat-tpl-lesson");
      row.dataset.lessonId = lesson.id;
      const link = /** @type {HTMLAnchorElement} */ (slot(row, "link"));
      link.href = lessonUrl(lesson.id);
      box.append(row);
    }
    slot(row, "text").textContent = lessonText(lesson);
    const title = /** @type {HTMLInputElement} */ (slot(row, "title"));
    title.value = lesson.title;
    this.panel.status(lessonText(lesson));
  }

  meta(ev) {
    const parts = [formatUsage(ev.usage), formatLatency(ev.latency_ms)].filter(Boolean);
    slot(this.el, "meta").textContent = parts.join(" | ");
  }

  finish(state) {
    this.finished = true;
    this.renderPending = false;
    this.renderText();
    this.el.removeAttribute("aria-busy");
    if (!this.text.trim() && !this.tools.size && state === "") {
      slot(this.el, "body").textContent = "(No text in this answer.)";
    }
    this.setState(state);
    for (const row of this.tools.values()) {
      if (row.classList.contains("chat-tool-running")) {
        row.classList.remove("chat-tool-running");
        slot(row, "state").textContent = "stopped";
      }
    }
  }
}

class ChatPanel {
  /** @param {HTMLElement} root */
  constructor(root) {
    this.root = root;
    this.log = byId("chat-log");
    this.form = /** @type {HTMLFormElement} */ (byId("chat-form"));
    this.input = /** @type {HTMLTextAreaElement} */ (byId("chat-input"));
    this.send = /** @type {HTMLButtonElement} */ (byId("chat-send"));
    this.stop = /** @type {HTMLButtonElement} */ (byId("chat-stop"));
    this.imageBox = /** @type {HTMLInputElement} */ (byId("chat-image"));
    this.imageNote = byId("chat-image-note");
    this.badge = byId("chat-model-badge");
    this.sessionsBox = byId("chat-sessions");
    this.sessionItems = byId("chat-session-items");
    this.sessionsToggle = byId("chat-sessions-toggle");
    this.sessionId = readStored(sessionStorage, SESSION_KEY);
    this.model = readModel(safeJSON(readStored(sessionStorage, MODEL_KEY)));
    this.busy = false;
    this.stopping = false;
    this.modelChecked = false;
    this.controller = null;
    this.stopTimer = 0;
    this.current = null;
    // Aborted when the log is cleared: block and chart loads in flight stop.
    this.logAbort = new AbortController();
    // Bumped by every log load and every turn: a load that resolves after a
    // newer one (or after a turn started) is dropped.
    this.loadToken = 0;
    this.pollTimer = 0;
    // Stop pressed before the server reported the turn ('start').
    this.pendingStop = false;
    this.turnStarted = false;
    this.flushing = false;
    // The user message just rendered from history (see renderStored).
    /** @type {{text: string, attachments: any[], userEl: HTMLElement} | null} */
    this.storedTurn = null;
    this.tray = new AttachTray({
      root,
      form: this.form,
      input: this.input,
      getContext: () => workspaceContext(document),
      getModel: () => this.model,
      status: (text) => this.status(text),
      onChange: () => this.onTrayChange(),
    });
    this.teach = new TeachToggle({
      input: this.input,
      ensureSession: () => this.ensureSession(),
      post: (url, body) => apiJSON("POST", url, body),
      status: (text) => this.status(text),
      isBusy: () => this.busy,
    });
    // Phase 9: the chat's persona (personas/picker.js).
    this.persona = new PersonaPicker({
      ensureSession: () => this.ensureSession(),
      request: (method, url, body) => apiJSON(method, url, body),
      status: (text) => this.status(text),
      isBusy: () => this.busy,
    });
  }

  start() {
    startLightbox(document);
    this.tray.start();
    this.teach.start();
    void this.persona.start();
    this.form.addEventListener("submit", (event) => {
      event.preventDefault();
      void this.submit();
    });
    // Enter sends, Shift+Enter is a newline; an IME composition is left alone.
    this.input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.isComposing) return;
      event.preventDefault();
      void this.submit();
    });
    this.stop.addEventListener("click", () => void this.stopTurn());
    byId("chat-new")?.addEventListener("click", () => this.newChat());
    this.sessionsToggle?.addEventListener("click", () => this.toggleSessions());
    this.sessionItems?.addEventListener("click", (event) => {
      const button = event.target instanceof Element ? event.target.closest("[data-session-id]") : null;
      if (button) void this.openSession(button.getAttribute("data-session-id") || "");
    });
    this.imageBox?.addEventListener("change", () => this.updateImageNote());
    this.log.addEventListener("click", (event) => this.onLogClick(event));
    this.showModel(this.model);
    if (this.sessionId) void this.openSession(this.sessionId, { quiet: true });
  }

  // --- model and image support ---------------------------------------------

  /**
   * Capability lookup before the first turn of a page: GET /api/chat/sessions
   * may carry the Analyst's model as {model: {provider, slug, vision}}.
   * 'start' events keep it fresh after that. Nothing is requested at page
   * load, so a workspace visit without chatting makes no chat calls.
   */
  /**
   * The first image in the tray: look the model up now, so the tray can say
   * before sending that a model without vision will not see the images.
   */
  onTrayChange() {
    if (this.modelChecked || !this.tray || !this.tray.tiles.length) return;
    this.modelChecked = true;
    void this.lookupModel();
  }

  async lookupModel() {
    try {
      const body = await apiJSON("GET", `${API}/sessions`);
      const model = readModel(body && body.model);
      if (model) this.setModel(model);
    } catch {
      // Not signed in or not offered: the turn's 'start' event tells us.
    }
  }

  setModel(model) {
    this.model = model;
    writeStored(sessionStorage, MODEL_KEY, model ? JSON.stringify(model) : null);
    this.showModel(model);
  }

  showModel(model) {
    const label = modelLabel(model);
    const row = byId("chat-model-row");
    if (row) row.hidden = !label;
    if (this.badge) {
      this.badge.textContent = label;
      this.badge.title = label ? `${label} (${visionLabel(model)})` : "";
    }
    this.updateImageNote();
  }

  updateImageNote() {
    if (!this.imageNote) return;
    const wanted = Boolean(this.imageBox && this.imageBox.checked);
    this.imageNote.replaceChildren();
    this.tray?.render();
    if (!wanted) {
      this.imageNote.textContent = "Chart image off: the Analyst gets the chart state and bar summaries only.";
    } else if (this.model && this.model.vision === true) {
      this.imageNote.textContent = "A clean image of the active chart is sent with each message.";
    } else if (this.model && this.model.vision === false) {
      this.imageNote.append(
        `${this.model.slug || "This model"} has no image input, so no chart image is sent. `,
        this.link("Choose a vision model", "/settings?tab=models"),
      );
    } else {
      this.imageNote.textContent = "A chart image is sent; the server passes it on only if the model accepts images.";
    }
  }

  // --- sessions ------------------------------------------------------------

  toggleSessions(force) {
    if (!this.sessionsBox) return;
    const open = force ?? this.sessionsBox.hidden;
    this.sessionsBox.hidden = !open;
    this.sessionsToggle?.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) void this.loadSessions();
  }

  async loadSessions() {
    const indicator = byId("chat-sessions-indicator");
    indicator?.classList.add("htmx-request");
    try {
      const body = await apiJSON("GET", `${API}/sessions`);
      const model = readModel(body && body.model);
      if (model) this.setModel(model);
      this.renderSessions(readSessions(body));
    } catch (err) {
      this.renderSessions([]);
      this.status(`Chats unavailable: ${err.message || err}`);
    } finally {
      indicator?.classList.remove("htmx-request");
    }
  }

  renderSessions(sessions) {
    if (!this.sessionItems) return;
    this.sessionItems.replaceChildren();
    for (const s of sessions) {
      const li = cloneTemplate("chat-tpl-session");
      const button = /** @type {HTMLElement} */ (li.querySelector("[data-session-id]"));
      button.setAttribute("data-session-id", s.id);
      if (s.id === this.sessionId) button.setAttribute("aria-current", "true");
      slot(li, "title").textContent = s.title;
      slot(li, "date").textContent = shortDate(s.updated);
      this.sessionItems.append(li);
    }
    const empty = byId("chat-sessions-empty");
    if (empty) empty.hidden = sessions.length > 0;
  }

  setSession(id) {
    this.sessionId = id;
    writeStored(sessionStorage, SESSION_KEY, id);
    for (const b of this.sessionItems ? this.sessionItems.querySelectorAll("[data-session-id]") : []) {
      if (b.getAttribute("data-session-id") === id) b.setAttribute("aria-current", "true");
      else b.removeAttribute("aria-current");
    }
  }

  newChat() {
    if (this.busy) return;
    this.setSession(null);
    this.clearLog();
    this.teach.show(false);
    this.persona.show(null);
    this.input.focus();
  }

  clearLog() {
    this.logAbort.abort();
    this.logAbort = new AbortController();
    window.clearTimeout(this.pollTimer);
    this.pollTimer = 0;
    destroyChartsIn(this.log);
    for (const node of Array.from(this.log.children)) {
      if (!node.hasAttribute("data-chat-empty")) node.remove();
    }
    this.showEmpty(true);
  }

  showEmpty(show) {
    const empty = this.log.querySelector("[data-chat-empty]");
    if (empty) /** @type {HTMLElement} */ (empty).hidden = !show;
  }

  async openSession(id, { quiet = false, polls = 0 } = {}) {
    if (!id || this.busy) return;
    const token = ++this.loadToken;
    try {
      const body = await apiJSON("GET", `${API}/sessions/${encodeURIComponent(id)}`);
      // A turn started (or another chat was opened) while this loaded:
      // clearing the log now would remove the live answer.
      if (token !== this.loadToken || this.busy) return;
      this.clearLog();
      this.setSession(id);
      this.teach.show(readTeachMode(body) === true);
      this.persona.show(readSessionPersona(body));
      const messages = readMessages(body);
      this.storedTurn = null;
      for (const m of messages) this.renderStored(m);
      this.storedTurn = null;
      this.showEmpty(messages.length === 0);
      this.scrollToBottom();
      if (messages.some((m) => m.role === "assistant" && m.status === "streaming")) {
        this.pollStreaming(id, polls);
      }
    } catch (err) {
      if (token !== this.loadToken) return;
      if (err instanceof StreamError && err.status === 404) {
        this.setSession(null);
        this.clearLog();
        this.teach.show(false);
        if (!quiet) this.status("That chat no longer exists.");
        return;
      }
      if (!quiet) this.logError({ code: "load_failed", text: `Chat not loaded: ${err.message || err}` });
    }
  }

  /**
   * An answer of this chat is still being written (a reload during a turn):
   * look again shortly and redraw once it has finished.
   */
  pollStreaming(id, polls) {
    window.clearTimeout(this.pollTimer);
    if (polls >= STREAMING_POLL_LIMIT) return;
    this.pollTimer = window.setTimeout(() => {
      this.pollTimer = 0;
      if (this.busy || this.sessionId !== id) return;
      void this.openSession(id, { quiet: true, polls: polls + 1 });
    }, STREAMING_POLL_MS);
  }

  renderStored(m) {
    if (m.role === "user") {
      const items = m.attachments.map(readAttachment).filter(Boolean).map((a) => ({ id: a.id, name: a.caption || "Attached image", caption: a.caption, thumbUrl: a.thumbUrl, url: a.url }));
      const userEl = this.addUser(m.text, items, m.imagesSent);
      // The answer after it may carry a no_vision warning: its "Send again"
      // needs this message's text and images, as a live turn has them.
      this.storedTurn = { text: m.text, attachments: items, userEl };
      return;
    }
    const view = new AssistantView(this);
    if (m.id) view.el.dataset.messageId = m.id;
    view.turn = this.storedTurn || null;
    this.storedTurn = null;
    this.log.append(view.el);
    if (m.status === "streaming") {
      // Not a finished empty answer: the server is still writing it.
      view.setAgent(m.agent);
      if (m.model) view.setModel(m.model);
      view.setState("Still writing...");
      slot(view.el, "body").textContent = "This answer is still being written. It appears here when it is done.";
      return;
    }
    if (m.brief) view.confidence = m.brief.confidence ?? null;
    view.setAgent(m.agent);
    if (m.model) view.setModel(m.model);
    for (const t of m.tools) {
      view.toolStart(t);
      view.toolEnd(t);
    }
    for (const w of m.warnings) view.warning(w);
    const text = m.text || (m.brief ? briefToMarkdown(m.brief) : "");
    view.text = text;
    for (const b of m.blocks) view.addBlock(b);
    view.annotations({ created: m.created, rejected: m.rejected });
    for (const l of m.lessons) view.lesson(l);
    view.meta(m);
    if (m.error) view.warning(m.error, "error");
    view.finish(m.status === "stopped" ? "Stopped" : "");
  }

  // --- a turn --------------------------------------------------------------

  /**
   * @param {string} text
   * @param {{id: string, name: string, caption: string, thumbUrl: string, url: string}[]} [attachments]
   * @param {boolean | null} [sentToModel]
   */
  addUser(text, attachments = [], sentToModel = null) {
    const el = cloneTemplate("chat-tpl-user");
    // User text is shown as typed (markdown subset, escaped), never as HTML.
    setSanitizedHtml(slot(el, "text"), renderMarkdown(text), MARKDOWN_POLICY);
    if (attachments.length) {
      const box = slot(el, "attachments");
      box.hidden = false;
      // One lightbox group per message: the arrows step through its images.
      const group = `msg-${this.log.children.length}-${Date.now()}`;
      for (const a of attachments) {
        const fig = cloneTemplate("chat-tpl-user-image");
        fig.dataset.attachmentId = a.id;
        const zoom = slot(fig, "zoom");
        zoom.dataset.lightbox = a.url;
        zoom.dataset.lightboxCaption = a.caption || a.name;
        zoom.dataset.lightboxGroup = group;
        zoom.setAttribute("aria-label", `Enlarge ${a.caption || a.name}`);
        const img = /** @type {HTMLImageElement} */ (slot(fig, "thumb"));
        img.src = a.thumbUrl;
        img.alt = a.caption || a.name;
        slot(fig, "caption").textContent = a.caption;
        box.append(fig);
      }
      this.setAttachmentState(el, attachments.length, sentToModel);
    }
    this.log.append(el);
    this.showEmpty(false);
    return el;
  }

  /** The "sent to the model" line under a user message's images. */
  setAttachmentState(el, count, sentToModel) {
    const line = slot(el, "attach-state");
    line.hidden = !count;
    line.textContent = attachmentsStatusText(count, sentToModel);
    line.dataset.sent = sentToModel === true ? "true" : sentToModel === false ? "false" : "";
  }

  async ensureSession() {
    if (this.sessionId) return this.sessionId;
    const id = readSessionId(await apiJSON("POST", `${API}/sessions`, {}));
    if (!id) throw new Error("the server did not return a chat id");
    this.setSession(id);
    return id;
  }

  /** The chart the user is looking at, from the workspace page. */
  chartContext() {
    const ctx = workspaceContext(document);
    const chart = {
      symbol: ctx.symbol || null,
      exchange: ctx.exchange || null,
      timeframe: ctx.timeframe || null,
      visible_range: ctx.visible_range || null,
      layout: ctx.layout || null,
    };
    return chart;
  }

  /**
   * Send the composer's message, or `resend` (after a model switch: the
   * same text and images again, `resend_of` naming the answer that could
   * not see them).
   * @param {{text: string, attachments: any[], resendOf: string} | null} [resend]
   */
  async submit(resend = null) {
    if (this.busy) return;
    if (!resend && this.tray.pending()) {
      this.status("Wait for the images to finish uploading.");
      return;
    }
    const attachments = resend ? resend.attachments : this.tray.ready();
    const typed = resend ? resend.text : this.input.value.trim();
    if (!typed && !attachments.length) return;
    if (!resend) {
      // A second Enter while the caption saves must not send twice.
      if (this.flushing) return;
      this.flushing = true;
      let saved = false;
      try {
        saved = await this.tray.flush();
      } finally {
        this.flushing = false;
      }
      if (!saved) {
        // The tile shows what failed; the tray stays so the user can fix it.
        this.status("A caption or chart link was not saved, so the message was not sent. Fix it and send again.");
        return;
      }
    }
    if (this.busy) return;
    const message = buildMessageBody({ text: typed, chart: null, attachmentIds: attachments.map((a) => a.id) });
    const text = message.text;
    // A chat restore still in flight must not clear this turn's answer.
    this.loadToken++;
    window.clearTimeout(this.pollTimer);
    this.pendingStop = false;
    this.turnStarted = false;
    this.setBusy(true);
    if (!resend) {
      this.input.value = "";
      this.tray.clearSent();
    }
    const userEl = this.addUser(text, attachments);
    const view = new AssistantView(this);
    view.turn = { text, attachments, userEl };
    this.current = view;
    view.setState("Thinking...");
    this.log.append(view.el);
    this.scrollToBottom();

    // Once per page: a model cached from an earlier page may have changed.
    if (!this.modelChecked) {
      this.modelChecked = true;
      await this.lookupModel();
    }
    const snap = snapshotForTurn(this.model, Boolean(this.imageBox && this.imageBox.checked), document);
    if (snap.reason && snap.reason.startsWith("capture_failed")) {
      view.warning({ code: "image_capture", text: "The chart image could not be captured, so this message was sent without it." });
    }
    let sawDone = false;
    let sawError = false;
    try {
      const sessionId = await this.ensureSession();
      if (this.pendingStop) {
        // Stopped before anything reached the server: nothing to tell it.
        this.pendingStop = false;
        view.finish("Stopped");
        return;
      }
      const body = { ...message, chart: this.chartContext() };
      if (resend && resend.resendOf) body.resend_of = resend.resendOf;
      if (snap.image) body.image = { mime_type: snap.image.mime_type, data: snap.image.data };
      // The image was wanted but held back for a model not known to see
      // images: the server checks the model and answers with a no_vision
      // warning, so the image is never dropped silently.
      if (snap.reason === "no_vision") body.image_requested = true;
      this.controller = new AbortController();
      await postSSE(`${API}/${encodeURIComponent(sessionId)}/messages`, body, {
        signal: this.controller.signal,
        csrfToken: csrfToken(),
        onEvent: (ev) => {
          const data = ev.data && typeof ev.data === "object" ? /** @type {any} */ (ev.data) : {};
          if (ev.event === "done") sawDone = true;
          if (ev.event === "error") sawError = true;
          this.onEvent(view, ev.event, data);
        },
      });
      if (!sawDone && !sawError) view.finish(this.stopping ? "Stopped" : "Interrupted");
    } catch (err) {
      if (err && err.name === "AbortError") {
        view.finish("Stopped");
      } else {
        view.warning(errorEvent(err), "error");
        view.finish("Failed");
      }
    } finally {
      window.clearTimeout(this.stopTimer);
      this.controller = null;
      this.current = null;
      this.stopping = false;
      this.pendingStop = false;
      this.turnStarted = false;
      this.setBusy(false);
      if (this.sessionsBox && !this.sessionsBox.hidden) void this.loadSessions();
    }
  }

  /**
   * @param {AssistantView} view
   * @param {string} name
   * @param {any} data
   */
  onEvent(view, name, data) {
    switch (name) {
      case "start": {
        if (data.message_id !== undefined) view.el.dataset.messageId = String(data.message_id);
        // Reflection and Skill-builder turns send their route; the Analyst
        // and Research turns send their agent.
        if (data.agent || data.route) view.setAgent(data.agent || data.route);
        const model = readModel(data.model);
        if (model) {
          this.setModel(model);
          view.setModel(model);
        }
        this.turnStarted = true;
        if (this.pendingStop) {
          // Stop was pressed before the server had the turn: tell it now.
          void this.sendStop();
          break;
        }
        view.setState("Working...");
        break;
      }
      case "delta":
        view.setState("Writing...");
        view.appendText(typeof data.text === "string" ? data.text : "");
        break;
      case "tool_start":
        view.toolStart(data);
        break;
      case "tool_end":
        view.toolEnd(data);
        break;
      case "block":
        view.addBlock(data);
        break;
      case "annotations":
        view.annotations(data);
        // Charts reload their annotations and the HTMX panel refreshes.
        announceAnnotationsChanged({ kind: "agent", created: Array.isArray(data.created) ? data.created : [] });
        break;
      case "chart_changed": {
        // The agent cleared its proposals or changed the pinned indicators:
        // the charts and the Annotations panel must not keep stale items.
        const reason = String(data.reason || "");
        if (reason === "annotations_cleared") {
          announceAnnotationsChanged({ kind: "agent-cleared", ids: Array.isArray(data.ids) ? data.ids : [] });
        } else if (reason === "indicator_added" || reason === "indicator_removed") {
          announceIndicatorsChanged({ reason, indicator_id: data.indicator_id ?? null });
        } else {
          announceAnnotationsChanged({ kind: "agent" });
        }
        break;
      }
      case "warning":
        view.warning(data);
        break;
      case "attachments": {
        const att = readAttachmentsEvent(data);
        const userEl = view.turn && view.turn.userEl;
        if (userEl) this.setAttachmentState(userEl, att.ids.length || view.turn.attachments.length, att.sentToModel);
        break;
      }
      case "lesson":
        view.lesson(data);
        break;
      case "proposal": {
        // A Reflection turn filed a proposal; it waits on the Learning page.
        const title = String(data.title ?? "").replace(/\s+/g, " ").trim().slice(0, 200);
        view.setState(`Proposal filed: ${title}`);
        this.status(`Proposal filed for review: ${title}`);
        break;
      }
      case "done":
        if (data.agent) view.setAgent(data.agent);
        if (data.route === "reflection") {
          // Show what the server stored: the summary and the proposal list.
          view.text = reflectionAnswer(data.summary ?? view.text, data.proposals);
        }
        if (Object.prototype.hasOwnProperty.call(data, "confidence")) view.confidence = data.confidence ?? null;
        view.meta(data);
        view.finish(data.stopped || data.status === "stopped" || this.stopping ? "Stopped" : "");
        this.status("Answer complete.");
        break;
      case "error":
        view.warning({ code: data.code || "error", text: data.text || "The Analyst could not answer." }, "error");
        view.finish("Failed");
        break;
      default:
        // Unknown events are ignored so the backend can add new ones.
        break;
    }
  }

  async stopTurn() {
    if (!this.busy || this.stopping) return;
    this.stopping = true;
    this.stop.disabled = true;
    this.current?.setState("Stopping...");
    if (!this.turnStarted || !this.sessionId) {
      // The server has not reported the turn yet (the chat or the model is
      // still being looked up, or 'start' has not arrived). Remember the
      // stop: submit() then sends nothing, or 'start' sends the stop. The
      // route keeps a turn running when the browser disconnects, so just
      // aborting here would leave it running on the server.
      this.pendingStop = true;
      return;
    }
    await this.sendStop();
  }

  /** POST /stop (retried once); only then may the stream be cut. */
  async sendStop() {
    this.pendingStop = false;
    const id = this.sessionId;
    if (!id) return;
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        await apiJSON("POST", `${API}/${encodeURIComponent(id)}/stop`, {});
        // The server ends the stream with 'done'; if it does not, cut it.
        this.stopTimer = window.setTimeout(() => this.controller?.abort(), STOP_GRACE_MS);
        return;
      } catch {
        // Retried once below.
      }
    }
    this.current?.warning({
      code: "stop_failed",
      text: "The server could not be told to stop, so the answer may still finish there. Reload the chat to see it.",
    });
    this.controller?.abort();
  }

  setBusy(busy) {
    this.busy = busy;
    this.send.disabled = busy;
    this.stop.hidden = !busy;
    this.stop.disabled = !busy;
    this.root.setAttribute("aria-busy", busy ? "true" : "false");
    if (this.teach.button) this.teach.button.disabled = busy;
    this.persona.setBusy(busy);
    if (!busy) this.input.focus();
  }

  // --- clicks in the log ---------------------------------------------------

  onLogClick(event) {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const suggest = target.closest("[data-suggest]");
    if (suggest) {
      this.input.value = suggest.getAttribute("data-suggest") || "";
      this.input.focus();
      return;
    }
    const open = target.closest("[data-open-in-workspace]");
    if (open) {
      const host = open.closest("[data-chat-chart]");
      const detail = openInWorkspaceDetail(/** @type {HTMLElement} */ (open).dataset.symbol ? /** @type {HTMLElement} */ (open).dataset : host ? /** @type {HTMLElement} */ (host).dataset : {});
      if (!detail) {
        this.status("This chart has no instrument to open.");
        return;
      }
      document.body.dispatchEvent(new CustomEvent("copilot:open-in-workspace", { detail }));
      this.status(`Opened ${detail.symbol} ${detail.timeframe} in the workspace chart.`);
      return;
    }
    const lessonAction = target.closest("[data-lesson-action]");
    if (lessonAction) {
      this.onLessonAction(/** @type {HTMLElement} */ (lessonAction));
      return;
    }
    const ref = target.closest("[data-ref]");
    if (ref) this.focusResult(ref.getAttribute("data-ref") || "", ref.closest(".chat-msg"));
  }

  /** "Edit title" opens the inline form; "Save" PATCHes the lesson. */
  onLessonAction(button) {
    const row = /** @type {HTMLElement | null} */ (button.closest("[data-lesson-id]"));
    if (!row) return;
    const form = slot(row, "edit");
    const title = /** @type {HTMLInputElement} */ (slot(row, "title"));
    const action = button.getAttribute("data-lesson-action");
    if (action === "edit") {
      form.hidden = false;
      title.focus();
      title.select();
    } else if (action === "cancel") {
      form.hidden = true;
    } else if (action === "save") {
      void this.saveLessonTitle(row, title, form, /** @type {HTMLButtonElement} */ (button));
    }
  }

  async saveLessonTitle(row, input, form, button) {
    const title = input.value.replace(/\s+/g, " ").trim().slice(0, 200);
    if (!title) {
      this.status("A lesson needs a title.");
      input.focus();
      return;
    }
    button.disabled = true;
    try {
      await apiJSON("PATCH", lessonApiUrl(row.dataset.lessonId || ""), { title });
      slot(row, "text").textContent = lessonText({ title, action: "updated" });
      form.hidden = true;
      this.status("Lesson title saved.");
    } catch (err) {
      this.status(`Lesson title not saved: ${err.message || err}`);
    } finally {
      button.disabled = false;
    }
  }

  // --- the vision switch -----------------------------------------------------

  /**
   * The no_vision callout: the warning text, then "Switch to <model>" when
   * the server suggests a vision model. After a switch it offers to send
   * the same message again so the images reach the new model; the images
   * stay on the message either way, never dropped.
   * @param {any} ev
   * @param {AssistantView | null} view
   */
  noVisionCallout(ev, view) {
    const nv = readNoVision(ev);
    const el = this.callout({ ...ev, text: nv.text }, "warning");
    const actions = document.createElement("span");
    actions.className = "chat-callout-actions";
    if (nv.suggestion) {
      const suggestion = nv.suggestion;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn-secondary btn-sm";
      button.dataset.switchModel = suggestion.slug;
      button.textContent = `Switch to ${suggestion.label}`;
      button.addEventListener("click", () => void this.switchModel(nv, actions, button, view));
      actions.append(button);
    }
    el.append(actions);
    return el;
  }

  async switchModel(nv, actions, button, view) {
    const suggestion = nv.suggestion;
    if (!suggestion) return;
    button.disabled = true;
    try {
      await apiJSON("POST", nv.switchUrl, switchBody(suggestion));
    } catch (err) {
      button.disabled = false;
      this.status(`Model not switched: ${err.message || err}`);
      return;
    }
    this.setModel({ provider: suggestion.provider || (this.model && this.model.provider) || "", slug: suggestion.slug, vision: true });
    const done = document.createElement("span");
    done.textContent = `The Analyst now uses ${suggestion.label}.`;
    actions.replaceChildren(done);
    const turn = view && view.turn;
    if (turn && turn.attachments.length) {
      const again = document.createElement("button");
      again.type = "button";
      again.className = "btn-primary btn-sm";
      again.dataset.resend = "true";
      again.textContent = "Send again with the images";
      again.addEventListener("click", () => {
        if (this.busy) {
          this.status("Wait for the current answer to finish.");
          return;
        }
        again.disabled = true;
        void this.submit({ text: turn.text, attachments: turn.attachments, resendOf: view.el.dataset.messageId || "" });
      });
      actions.append(again);
      again.focus();
    }
    this.status(`Switched the Analyst to ${suggestion.label}.`);
  }

  /** Open and highlight the tool row a tr_ reference points at. */
  focusResult(resultId, message) {
    const scope = message || this.log;
    const rows = Array.from(scope.querySelectorAll("[data-result-id]"));
    const row = /** @type {HTMLDetailsElement | undefined} */ (rows.find((r) => r.getAttribute("data-result-id") === resultId));
    if (!row) {
      this.status(`Tool result ${resultId} is not in this answer.`);
      return;
    }
    row.open = true;
    row.classList.add("chat-tool-highlight");
    row.scrollIntoView({ block: "nearest" });
    window.setTimeout(() => row.classList.remove("chat-tool-highlight"), 1600);
    row.querySelector("summary")?.focus();
  }

  // --- small UI pieces -----------------------------------------------------

  link(label, href) {
    const a = document.createElement("a");
    a.href = href;
    a.textContent = label;
    return a;
  }

  /** A warning or error callout with its fix link (Settings > Models, Sign in). */
  callout(ev, kind) {
    const el = cloneTemplate("chat-tpl-warning");
    el.classList.add(kind === "error" ? "chat-callout-error" : "chat-callout-warning");
    if (kind === "error") el.setAttribute("role", "alert");
    el.dataset.code = String(ev.code || "");
    slot(el, "text").textContent = String(ev.text || ev.message || ev.code || "Something went wrong.");
    const fix = kind === "error" ? errorLink(ev) : warningLink(ev.code);
    const a = /** @type {HTMLAnchorElement} */ (slot(el, "link"));
    if (fix) {
      a.hidden = false;
      a.href = fix.href;
      a.textContent = fix.label;
    }
    return el;
  }

  logError(ev) {
    const el = this.callout(ev, "error");
    this.log.append(el);
    this.showEmpty(false);
  }

  status(text) {
    const box = byId("chat-status");
    if (box) box.textContent = text;
  }

  nearBottom() {
    return this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < STICKY_PX;
  }

  scrollToBottom() {
    this.log.scrollTop = this.log.scrollHeight;
  }
}

function safeJSON(text) {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function shortDate(value) {
  if (!value) return "";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

/** A failed POST as a callout: sign-in and session problems get their codes. */
function errorEvent(err) {
  if (err instanceof StreamError) {
    const body = /** @type {any} */ (err.body) || {};
    const code = typeof body.code === "string" ? body.code : err.status === 401 ? "session_expired" : err.status === 409 ? "busy" : "request_failed";
    let text = err.message;
    if (err.status === 401 && !body.code) text = "Your login has expired. Reload the page and log in again.";
    if (err.status === 403 && /csrf/i.test(text)) text = "The page is out of date. Reload it and try again.";
    return { code, text };
  }
  return { code: "network", text: `The Analyst could not be reached: ${String((err && err.message) || err)}` };
}

const root = document.getElementById("chat-root");
if (root) new ChatPanel(root).start();
