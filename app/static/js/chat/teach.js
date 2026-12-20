// Teach mode: a toggle in the chat panel and the banner that says it is on.
//
// In Teach mode the user explains and attaches examples; the Analyst asks
// clarifying questions instead of running a full analysis and everything
// said is captured into lessons (the server's side). The mode belongs to the
// chat session: POST /api/chat/sessions/{id}/teach {on} stores it, and the
// session body (GET /api/chat/sessions/{id}) carries it back as teach_mode,
// so reopening a chat restores the toggle. Turning it on in a new chat
// creates the session first.
//
// The pure helpers have no DOM and are unit tested under node
// (tests/js/chat_attach.test.mjs); TeachToggle is constructed by chat.js.

export const TEACH_PLACEHOLDER = "Explain what the Analyst should learn, and attach examples...";

/** The body of POST /api/chat/sessions/{id}/teach. */
export function teachBody(on) {
  return { on: on === true };
}

/** The teach URL of a session. */
export function teachUrl(sessionId) {
  return `/api/chat/sessions/${encodeURIComponent(String(sessionId))}/teach`;
}

/**
 * Teach mode from a session body or the teach route's answer, or null when
 * the body does not say ({teach_mode}, {session: {teach_mode}}, {on}).
 * @param {any} body
 * @returns {boolean | null}
 */
export function readTeachMode(body) {
  if (!body || typeof body !== "object") return null;
  for (const value of [body.teach_mode, body.session && body.session.teach_mode, body.on, body.teach]) {
    if (value === true || value === false) return value;
  }
  return null;
}

export class TeachToggle {
  /**
   * @param {{
   *   input: HTMLTextAreaElement,
   *   ensureSession: () => Promise<string>,
   *   post: (url: string, body: object) => Promise<any>,
   *   status: (text: string) => void,
   *   isBusy: () => boolean,
   * }} options
   */
  constructor(options) {
    this.button = /** @type {HTMLButtonElement | null} */ (document.getElementById("chat-teach"));
    this.banner = document.getElementById("chat-teach-banner");
    this.input = options.input;
    this.ensureSession = options.ensureSession;
    this.post = options.post;
    this.status = options.status;
    this.isBusy = options.isBusy;
    this.on = false;
    this.saving = false;
    this.placeholder = this.input.getAttribute("placeholder") || "";
  }

  start() {
    this.button?.addEventListener("click", () => void this.toggle());
    this.show(false);
  }

  /** Reflect a session's stored mode (or off for a new chat). */
  show(on) {
    this.on = on === true;
    if (this.button) {
      this.button.setAttribute("aria-pressed", this.on ? "true" : "false");
      this.button.textContent = this.on ? "Teaching" : "Teach";
      this.button.title = this.on ? "Teach mode is on: press to go back to analysis" : "Teach the Analyst: explain, attach examples, save lessons";
    }
    if (this.banner) this.banner.hidden = !this.on;
    this.input.setAttribute("placeholder", this.on ? TEACH_PLACEHOLDER : this.placeholder);
  }

  async toggle() {
    if (this.saving || this.isBusy()) return;
    const next = !this.on;
    this.saving = true;
    if (this.button) this.button.disabled = true;
    try {
      const id = await this.ensureSession();
      const answer = await this.post(teachUrl(id), teachBody(next));
      const stored = readTeachMode(answer);
      this.show(stored === null ? next : stored);
      this.status(this.on ? "Teach mode on." : "Teach mode off.");
    } catch (err) {
      this.status(`Teach mode not changed: ${String((err && err.message) || err)}`);
    } finally {
      this.saving = false;
      if (this.button) this.button.disabled = false;
    }
  }
}
