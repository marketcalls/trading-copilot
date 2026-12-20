// The chat's persona picker: a select in the Workspace chat panel.
//
// Each chat uses one persona (Phase 9). The options come from GET
// /api/personas; choosing one stores it with PUT
// /api/chat/sessions/{id}/persona {persona_id} (a new chat is created first),
// and the session body (GET /api/chat/sessions/{id}) carries it back as
// persona_id, so reopening a chat restores the choice. A new chat shows the
// default persona, which the server stamps on it when it is created.
//
// Option labels are set with textContent (persona names are user text). The
// pure helpers have no DOM and are unit tested under node
// (tests/js/personas_picker.test.mjs); PersonaPicker is built by chat.js.

/** The persona URL of a session. */
export function personaUrl(sessionId) {
  return `/api/chat/sessions/${encodeURIComponent(String(sessionId))}/persona`;
}

/** The body of PUT /api/chat/sessions/{id}/persona. */
export function personaBody(personaId) {
  return { persona_id: typeof personaId === "string" && personaId ? personaId : null };
}

/**
 * The persona list from GET /api/personas: [{id, name, is_default}] and the
 * default id. Anything malformed is dropped.
 * @param {any} body
 * @returns {{personas: {id: string, name: string, isDefault: boolean}[], defaultId: string | null}}
 */
export function readPersonas(body) {
  const list = body && Array.isArray(body.personas) ? body.personas : [];
  const personas = [];
  for (const item of list) {
    if (!item || typeof item.id !== "string" || typeof item.name !== "string") continue;
    personas.push({ id: item.id, name: item.name, isDefault: item.is_default === true });
  }
  let defaultId = body && typeof body.default_id === "string" ? body.default_id : null;
  if (!defaultId) {
    const found = personas.find((p) => p.isDefault);
    defaultId = found ? found.id : null;
  }
  return { personas, defaultId };
}

/**
 * The persona id a session body names ({persona_id} or {session: {persona_id}}),
 * or null when it does not say.
 * @param {any} body
 * @returns {string | null}
 */
export function readSessionPersona(body) {
  if (!body || typeof body !== "object") return null;
  for (const value of [body.persona_id, body.session && body.session.persona_id]) {
    if (typeof value === "string" && value) return value;
  }
  return null;
}

/** The option label of a persona. */
export function optionLabel(persona) {
  return persona.isDefault ? `${persona.name} (default)` : persona.name;
}

export class PersonaPicker {
  /**
   * @param {{
   *   ensureSession: () => Promise<string>,
   *   request: (method: string, url: string, body?: object) => Promise<any>,
   *   status: (text: string) => void,
   *   isBusy: () => boolean,
   * }} options
   */
  constructor(options) {
    this.row = document.getElementById("chat-persona-row");
    this.select = /** @type {HTMLSelectElement | null} */ (document.getElementById("chat-persona"));
    this.ensureSession = options.ensureSession;
    this.request = options.request;
    this.status = options.status;
    this.isBusy = options.isBusy;
    this.defaultId = null;
    this.current = null;
    this.saving = false;
  }

  async start() {
    if (!this.select) return;
    this.select.addEventListener("change", () => void this.choose(this.select ? this.select.value : ""));
    try {
      const { personas, defaultId } = readPersonas(await this.request("GET", "/api/personas"));
      this.defaultId = defaultId;
      this.fill(personas);
      if (this.row) this.row.hidden = personas.length === 0;
      this.show(this.current);
    } catch {
      // Without the list the chat still works with its stored persona.
      if (this.row) this.row.hidden = true;
    }
  }

  fill(personas) {
    if (!this.select) return;
    this.select.replaceChildren();
    for (const persona of personas) {
      const option = document.createElement("option");
      option.value = persona.id;
      option.textContent = optionLabel(persona);
      this.select.append(option);
    }
  }

  /** Reflect a session's persona (null: a new chat, which uses the default). */
  show(personaId) {
    this.current = personaId || null;
    if (!this.select) return;
    const wanted = this.current || this.defaultId;
    const known = Array.from(this.select.options).some((o) => o.value === wanted);
    if (wanted && known) this.select.value = wanted;
  }

  setBusy(busy) {
    if (this.select) this.select.disabled = busy || this.saving;
  }

  async choose(personaId) {
    if (this.saving || this.isBusy() || !personaId) return;
    const previous = this.current;
    this.saving = true;
    this.setBusy(true);
    try {
      const id = await this.ensureSession();
      const answer = await this.request("PUT", personaUrl(id), personaBody(personaId));
      const stored = readSessionPersona(answer) || personaId;
      this.show(stored);
      const name = this.select && this.select.selectedOptions[0] ? this.select.selectedOptions[0].textContent : "";
      this.status(`Persona for this chat: ${name}.`);
    } catch (err) {
      this.show(previous);
      this.status(`Persona not changed: ${String((err && err.message) || err)}`);
    } finally {
      this.saving = false;
      this.setBusy(this.isBusy());
    }
  }
}
