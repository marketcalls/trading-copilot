// Pure helpers for the chat panel: labels, warning links, and tolerant
// readers for the chat API's JSON (sessions, stored messages, model info).
//
// The readers accept the field names in the Phase 5 contract plus a few
// obvious aliases, so a small naming difference in the backend degrades to a
// missing detail instead of a broken panel. No DOM: unit tested under node.

export const PROVIDER_LABELS = {
  chatgpt_plan: "ChatGPT plan",
  openai_key: "OpenAI API key",
};

/** Where to fix model problems (model lists, vision): Settings > Models. */
export const MODELS_URL = "/settings?tab=models";
/** Sign in with ChatGPT (and the OpenAI API key) live on Settings > Secrets. */
export const SIGN_IN_URL = "/settings?tab=secrets";

/**
 * Normalised model info, or null.
 * @param {any} raw {provider, slug, vision}
 * @returns {{provider: string, slug: string, vision: boolean | null} | null}
 */
export function readModel(raw) {
  if (!raw || typeof raw !== "object") return null;
  const slug = typeof raw.slug === "string" ? raw.slug : typeof raw.model === "string" ? raw.model : "";
  const provider = typeof raw.provider === "string" ? raw.provider : "";
  if (!slug && !provider) return null;
  const vision = raw.vision === true ? true : raw.vision === false ? false : null;
  return { provider, slug, vision };
}

/** "ChatGPT plan gpt-5.2" style text for the model badge. */
export function modelLabel(model) {
  if (!model) return "";
  const provider = PROVIDER_LABELS[model.provider] || model.provider || "";
  return [provider, model.slug].filter(Boolean).join(" ");
}

/**
 * Which agent wrote an answer, as the message header names it. The server
 * stores it on every answer (chat_messages.agent) and sends it in the
 * stream's start and done events; anything unknown (or an answer from
 * before Phase 9) is the Analyst's.
 */
export const AGENT_LABELS = Object.freeze({
  analyst: "Analyst",
  research: "Research",
  reflection: "Reflection",
  skill_builder: "Skill builder",
});

/** @param {unknown} agent */
export function readAgent(agent) {
  return typeof agent === "string" && Object.prototype.hasOwnProperty.call(AGENT_LABELS, agent) ? agent : "analyst";
}

/** @param {unknown} agent */
export function agentLabel(agent) {
  return AGENT_LABELS[readAgent(agent)];
}

/** Short image-support text for the badge and the composer note. */
export function visionLabel(model) {
  if (!model) return "image support unknown";
  if (model.vision === true) return "sees images";
  if (model.vision === false) return "no image input";
  return "image support unknown";
}

/**
 * The action link for a warning or error code.
 * @param {string} code
 * @returns {{href: string, label: string} | null}
 */
export function warningLink(code) {
  const c = String(code || "").toLowerCase();
  // Resending is the fix here, not a setting: the model can see images.
  if (c === "image_not_attached") return null;
  if (/sign|auth|login|token|credential/.test(c)) return { href: SIGN_IN_URL, label: "Sign in" };
  if (/vision|image|model|provider/.test(c)) return { href: MODELS_URL, label: "Settings > Models" };
  return null;
}

/**
 * The action link of an error event: the server's own action (for example
 * "Add an OpenAI API key" with a plan usage limit) when it is a same-site
 * Settings path, else the link for its code.
 * @param {any} ev
 * @returns {{href: string, label: string} | null}
 */
export function errorLink(ev) {
  const href = String(ev?.action_href || "");
  const label = String(ev?.action_label || "").trim();
  if (label && /^\/settings(?:[?#]|$)/.test(href)) return { href, label };
  return warningLink(ev?.code);
}

/** "1.4 s" or "820 ms". */
export function formatLatency(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n < 0) return "";
  return n >= 1000 ? `${(n / 1000).toFixed(1)} s` : `${Math.round(n)} ms`;
}

/**
 * "1,234 in / 567 out tokens" from a usage object (any common field names).
 * @param {any} usage
 */
export function formatUsage(usage) {
  if (!usage || typeof usage !== "object") return "";
  const pick = (...keys) => {
    for (const k of keys) if (Number.isFinite(Number(usage[k])) && usage[k] !== null) return Number(usage[k]);
    return null;
  };
  const input = pick("input_tokens", "prompt_tokens", "input");
  const output = pick("output_tokens", "completion_tokens", "output");
  const total = pick("total_tokens", "total");
  const fmt = (n) => n.toLocaleString("en-IN");
  if (input !== null && output !== null) return `${fmt(input)} in / ${fmt(output)} out tokens`;
  if (total !== null) return `${fmt(total)} tokens`;
  return "";
}

/** A short, single-line rendering of tool arguments for an activity row. */
export function summarizeArgs(args, max = 120) {
  if (args == null) return "";
  let text = typeof args === "string" ? args : "";
  if (!text) {
    try {
      text = JSON.stringify(args);
    } catch {
      text = String(args);
    }
  }
  text = text.replace(/\s+/g, " ").trim();
  return text.length > max ? `${text.slice(0, max - 3)}...` : text;
}

/**
 * Session rows from GET /api/chat/sessions ({sessions: [...]} or a bare list).
 * @param {any} body
 * @returns {{id: string, title: string, updated: string}[]}
 */
export function readSessions(body) {
  const list = Array.isArray(body) ? body : body && Array.isArray(body.sessions) ? body.sessions : [];
  return list
    .filter((s) => s && (typeof s.id === "string" || typeof s.id === "number"))
    .map((s) => ({
      id: String(s.id),
      title: String(s.title || "").trim() || "Untitled chat",
      updated: String(s.updated_at || s.last_message_at || s.created_at || ""),
    }));
}

/** The new session id from POST /api/chat/sessions ({id} or {session: {id}}). */
export function readSessionId(body) {
  if (!body || typeof body !== "object") return null;
  const id = body.id ?? body.session_id ?? (body.session && body.session.id);
  return id === undefined || id === null || id === "" ? null : String(id);
}

/**
 * A stored message from GET /api/chat/sessions/{id}.
 * @param {any} m
 */
export function readMessage(m) {
  if (!m || typeof m !== "object") return null;
  const role = m.role === "user" ? "user" : "assistant";
  const tools = Array.isArray(m.tools) ? m.tools : Array.isArray(m.tool_calls) ? m.tool_calls : [];
  const ann = m.annotations && typeof m.annotations === "object" ? m.annotations : {};
  return {
    id: m.id === undefined || m.id === null ? "" : String(m.id),
    role,
    text: typeof m.text === "string" ? m.text : typeof m.content === "string" ? m.content : "",
    brief: m.brief && typeof m.brief === "object" ? m.brief : null,
    model: readModel(m.model || (m.model_slug ? { provider: m.model_provider, slug: m.model_slug } : null)),
    agent: readAgent(m.agent),
    tools: tools.map((t) => ({
      call_id: String(t.call_id ?? t.id ?? ""),
      name: String(t.name ?? t.tool ?? "tool"),
      args_summary: summarizeArgs(t.args_summary ?? t.args ?? t.arguments ?? ""),
      ok: t.ok !== false,
      result_id: t.result_id ? String(t.result_id) : "",
      summary: String(t.summary ?? t.error ?? ""),
    })),
    blocks: Array.isArray(m.blocks) ? m.blocks : [],
    created: Array.isArray(ann.created) ? ann.created : Array.isArray(m.annotations_created) ? m.annotations_created : [],
    rejected: Array.isArray(ann.rejected) ? ann.rejected : [],
    warnings: Array.isArray(m.warnings) ? m.warnings : [],
    error: m.error && typeof m.error === "object" ? m.error : null,
    usage: m.usage || null,
    latency_ms: m.latency_ms ?? null,
    status: typeof m.status === "string" ? m.status : "",
    // Phase 6: images sent with a user message ([{id, url, thumb_url,
    // caption}]), whether they reached the model, and lessons an answer
    // saved ([{lesson_id, title}]).
    attachments: Array.isArray(m.attachments) ? m.attachments : [],
    imagesSent: m.images_sent_to_model === true ? true : m.images_sent_to_model === false ? false : null,
    lessons: Array.isArray(m.lessons) ? m.lessons : [],
  };
}

/**
 * Messages from a session body ({messages: [...]} or {session: {messages}}).
 * @param {any} body
 */
export function readMessages(body) {
  const list = body && Array.isArray(body.messages)
    ? body.messages
    : body && body.session && Array.isArray(body.session.messages)
      ? body.session.messages
      : [];
  return list.map(readMessage).filter(Boolean);
}

/** Text of a refused drawing for the annotations row. */
export function rejectedText(r) {
  if (!r) return "";
  if (typeof r === "string") return r;
  const parts = [r.error, r.hint].filter((x) => typeof x === "string" && x);
  return parts.join(": ") || "refused";
}
