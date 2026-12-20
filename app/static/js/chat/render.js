// Safe rendering of model text: a tiny markdown subset, escape first.
//
// The model's text is untrusted (it can echo anything a tool result or a
// prompt contained), so every character is HTML-escaped before any markup is
// added, and the only markup added is a fixed set of tags with fixed
// attributes: p, br, strong, em, code, pre, ul, ol, li, h4, section, span.
// Links and images are not part of the subset: a URL in an answer stays text.
// The result is still passed through the DOM allow-list in sanitize.js before
// it reaches the page, so a bug here cannot become script.
//
// The structured brief (Facts / Interpretation / Drawings proposed / Applied /
// note) is recognised from its section headings and wrapped in styled
// sections; the confidence level becomes a chip; tool result ids (tr_3)
// become reference chips that point at the tool activity rows.
//
// No DOM here: unit tested under node (tests/js/chat_render.test.mjs).

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

/** Escape text for HTML element content and quoted attribute values. */
export function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (ch) => ESCAPES[ch]);
}

/** Longest answer we render; anything past it is cut with a marker. */
export const MAX_RENDER_CHARS = 200_000;

// Private-use code points cannot come from escaped input (they are stripped
// first), so they delimit placeholders safely.
const PH_OPEN = "\uE000";
const PH_CLOSE = "\uE001";
const PH_RE = new RegExp(`${PH_OPEN}(\\d+)${PH_CLOSE}`, "g");

/**
 * Inline markup on one escaped line: `code`, **bold**, *italic* / _italic_,
 * and tool result references.
 * @param {string} escaped already escaped text
 */
export function inline(escaped) {
  const held = [];
  const hold = (html) => {
    held.push(html);
    return `${PH_OPEN}${held.length - 1}${PH_CLOSE}`;
  };
  let out = escaped.replace(/`([^`]+)`/g, (_, code) => hold(`<code>${code}</code>`));
  out = out.replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/__([^_]+?)__/g, "<strong>$1</strong>");
  out = out.replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>");
  out = out.replace(/(^|[\s(])_([^_\s][^_]*?)_(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>");
  out = out.replace(
    /\b(tr_\d{1,6})\b/g,
    '<span class="chat-ref" data-ref="$1" title="Tool result $1">$1</span>',
  );
  return out.replace(PH_RE, (_, n) => held[Number(n)]);
}

const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const BULLET_RE = /^\s*[-*+]\s+(.*)$/;
const ORDERED_RE = /^\s*\d{1,3}[.)]\s+(.*)$/;
const FENCE_RE = /^\s*```/;

/**
 * Block markup on raw text (escaping happens here, line by line).
 * @param {string} text
 */
export function renderMarkdown(text) {
  let source = String(text ?? "").replace(/[\u0000\uE000\uE001]/g, "");
  let truncated = false;
  if (source.length > MAX_RENDER_CHARS) {
    source = source.slice(0, MAX_RENDER_CHARS);
    truncated = true;
  }
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let para = [];
  let list = null; // {tag, items}
  let code = null; // string[] while inside a fence

  const flushPara = () => {
    if (para.length) out.push(`<p>${para.map((l) => inline(escapeHtml(l))).join("<br>")}</p>`);
    para = [];
  };
  const flushList = () => {
    if (list) {
      const items = list.items.map((i) => `<li>${inline(escapeHtml(i))}</li>`).join("");
      out.push(`<${list.tag}>${items}</${list.tag}>`);
    }
    list = null;
  };

  for (const line of lines) {
    if (code) {
      if (FENCE_RE.test(line)) {
        out.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
        code = null;
      } else {
        code.push(line);
      }
      continue;
    }
    if (FENCE_RE.test(line)) {
      flushPara();
      flushList();
      code = [];
      continue;
    }
    if (!line.trim()) {
      flushPara();
      flushList();
      continue;
    }
    const heading = HEADING_RE.exec(line);
    if (heading) {
      flushPara();
      flushList();
      out.push(`<h4>${inline(escapeHtml(heading[2].trim()))}</h4>`);
      continue;
    }
    const bullet = BULLET_RE.exec(line);
    const ordered = bullet ? null : ORDERED_RE.exec(line);
    if (bullet || ordered) {
      flushPara();
      const tag = bullet ? "ul" : "ol";
      if (!list || list.tag !== tag) {
        flushList();
        list = { tag, items: [] };
      }
      list.items.push((bullet || ordered)[1]);
      continue;
    }
    if (list && /^\s{2,}\S/.test(line)) {
      // A wrapped list item continues the previous item.
      list.items[list.items.length - 1] += ` ${line.trim()}`;
      continue;
    }
    flushList();
    para.push(line);
  }
  // An unterminated fence (still streaming) renders as code so far.
  if (code) out.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
  flushPara();
  flushList();
  if (truncated) out.push('<p class="chat-truncated">[answer cut: too long to show]</p>');
  return out.join("");
}

// --- Structured brief -------------------------------------------------------

/** Section keys in display order, with the headings the model may use. */
export const BRIEF_SECTIONS = [
  { key: "facts", title: "Facts", match: /^facts?\b/i },
  { key: "interpretation", title: "Interpretation", match: /^interpretation\b/i },
  { key: "drawings", title: "Drawings proposed", match: /^drawings?\b/i },
  { key: "applied", title: "Applied", match: /^applied\b/i },
  { key: "note", title: "Note", match: /^(note|disclaimer|not financial advice)\b/i },
];

// Heading forms, kept in step with the server parser (app/agents/brief.py):
// - marked up: "## Facts" or "**Facts**" (optionally with a colon), where
//   the name only has to start with a section word ("### Applied memories,
//   best practices and skills");
// - a bold lead-in with text after it ("**Facts:** close above the zone");
// - a bare line only when it is exactly a known title, optionally followed
//   by a colon ("Facts", "Drawings proposed:"). A prose line that merely
//   starts with such a word ("Note that volume was light") stays prose:
//   it is never swallowed into an empty section.
const MARKED_HEADING_RE = /^\s*(?:#{1,6}\s*(?:\*\*|__)?|(?:\*\*|__))\s*([A-Za-z][A-Za-z ,&/()-]{1,60}?)\s*:?\s*(?:\*\*|__)?\s*:?\s*#*\s*$/;
const LEAD_IN_RE = /^\s*(?:#{1,6}\s*)?(?:\*\*|__)([A-Za-z][A-Za-z ,&/()-]{1,60}?)\s*:?\s*(?:\*\*|__)\s*:?\s*(\S.*)$/;
const BARE_TITLE_RE = /^\s*(facts|interpretation|drawings proposed|drawings|applied(?: memories, best practices and skills)?|note|disclaimer|not financial advice)\s*:?\s*$/i;

function matchSection(name) {
  for (const section of BRIEF_SECTIONS) if (section.match.test(name.trim())) return section;
  return null;
}

/**
 * Which brief section a line opens, with any text after the heading on the
 * same line, or null.
 * @param {string} line
 * @returns {{section: {key: string, title: string}, rest: string} | null}
 */
export function sectionOf(line) {
  const marked = MARKED_HEADING_RE.exec(line);
  if (marked) {
    const section = matchSection(marked[1]);
    return section ? { section, rest: "" } : null;
  }
  const lead = LEAD_IN_RE.exec(line);
  if (lead) {
    const section = matchSection(lead[1]);
    return section ? { section, rest: lead[2] } : null;
  }
  const bare = BARE_TITLE_RE.exec(line);
  if (bare) {
    const section = matchSection(bare[1]);
    return section ? { section, rest: "" } : null;
  }
  return null;
}

/**
 * Split an answer into its brief sections. Text before the first section
 * heading is the preamble. Returns null when the answer is not a brief.
 * @param {string} text
 * @returns {{preamble: string, sections: {key: string, title: string, body: string}[]} | null}
 */
export function splitBrief(text) {
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  const sections = [];
  const preamble = [];
  let current = null;
  let inFence = false;
  for (const line of lines) {
    if (FENCE_RE.test(line)) inFence = !inFence;
    const found = inFence ? null : sectionOf(line);
    if (found) {
      current = { key: found.section.key, title: found.section.title, lines: [] };
      if (found.rest) current.lines.push(found.rest);
      sections.push(current);
      continue;
    }
    (current ? current.lines : preamble).push(line);
  }
  if (!sections.length) return null;
  return {
    preamble: preamble.join("\n").trim(),
    sections: sections.map((s) => ({ key: s.key, title: s.title, body: s.lines.join("\n").trim() })),
  };
}

// One vocabulary with the server (app/agents/brief.py _CONFIDENCE): a line
// that starts with "Confidence" (optionally "level"), then the level word.
// This is only the preview while the answer streams; once the server has
// parsed it, its value (the 'done' event, the stored brief) wins.
const CONFIDENCE_RE = /^[^\w\n]*confidence(?:[ \t]+level)?[^\w\n]*(very[ \t]+high|very[ \t]+low|high|medium|moderate|low)\b/im;

/**
 * The confidence level stated in a piece of text, normalised to
 * "high" | "medium" | "low", or null.
 * @param {string} text
 */
export function confidenceOf(text) {
  const m = CONFIDENCE_RE.exec(String(text ?? ""));
  if (!m) return null;
  const level = m[1].toLowerCase();
  if (level.includes("high")) return "high";
  if (level.includes("low")) return "low";
  return "medium";
}

/** The chip for a confidence level (a fixed vocabulary, so nothing to escape). */
export function confidenceChip(level) {
  if (!["high", "medium", "low"].includes(level)) return "";
  return `<span class="chat-confidence chat-confidence-${level}">Confidence: ${level}</span>`;
}

/**
 * Render an answer: a brief gets one styled section per part, anything else
 * is plain markdown.
 * @param {string} text
 * @param {{confidence?: string | null}} [options] the server's parsed
 *   confidence; when given (even null) it replaces the local preview, so the
 *   chip always shows what is stored.
 */
export function renderAnswer(text, options = {}) {
  const brief = splitBrief(text);
  if (!brief) return renderMarkdown(text);
  const known = Object.prototype.hasOwnProperty.call(options, "confidence") && options.confidence !== undefined;
  const parts = [];
  if (brief.preamble) parts.push(renderMarkdown(brief.preamble));
  for (const section of brief.sections) {
    let title = `<h4 class="chat-brief-title">${escapeHtml(section.title)}</h4>`;
    if (section.key === "interpretation") {
      const level = known ? options.confidence : confidenceOf(section.body);
      if (level) title = `<h4 class="chat-brief-title">${escapeHtml(section.title)} ${confidenceChip(level)}</h4>`;
    }
    const body = section.body
      ? renderMarkdown(section.body)
      : '<p class="chat-brief-empty">None.</p>';
    parts.push(`<section class="chat-brief chat-brief-${section.key}">${title}${body}</section>`);
  }
  return parts.join("");
}

/**
 * Markdown for a stored structured brief (GET /api/chat/sessions/{id} may
 * return the parsed parts instead of, or as well as, the text). Every field
 * is optional; lists may hold strings or {text, result_ids} objects.
 * @param {any} brief
 */
export function briefToMarkdown(brief) {
  if (!brief || typeof brief !== "object") return "";
  const item = (x) => {
    if (x == null) return "";
    if (typeof x === "string") return x;
    const text = String(x.text ?? x.label ?? x.summary ?? x.name ?? "");
    const ids = Array.isArray(x.result_ids) ? x.result_ids : x.result_id ? [x.result_id] : [];
    return ids.length ? `${text} (${ids.map(String).join(", ")})` : text;
  };
  const list = (xs) => (Array.isArray(xs) ? xs.map(item).filter(Boolean).map((t) => `- ${t}`) : []);
  const out = ["## Facts", ...list(brief.facts), ""];
  const interp = brief.interpretation;
  out.push("## Interpretation");
  if (interp && typeof interp === "object") {
    if (interp.text) out.push(String(interp.text));
    if (interp.confidence) out.push(`Confidence: ${String(interp.confidence)}`);
  } else if (interp) {
    out.push(String(interp));
  }
  out.push("", "## Drawings proposed", ...list(brief.drawings), "");
  out.push("## Applied", ...list(brief.applied), "");
  if (brief.disclaimer || brief.note) out.push("## Note", String(brief.disclaimer || brief.note));
  return out.join("\n");
}

/** The fixed note under every assistant answer. */
export const ADVICE_NOTE =
  "Not financial advice. This is chart analysis for study; the copilot never places orders.";

// --- Attachments, lessons and the vision switch (Phase 6) --------------------
//
// Readers for the 'attachments' and 'lesson' events and the no_vision
// warning, and the texts shown for them. Tolerant like format.js: a missing
// field degrades to a missing detail, never a broken panel.

/** Analyst model override (Settings > Models), the default target of "Switch to". */
export const MODEL_OVERRIDE_URL = "/settings/models/override";

function idList(value) {
  if (!Array.isArray(value)) return [];
  const out = [];
  for (const v of value) {
    if ((typeof v === "string" && v) || typeof v === "number") {
      const s = String(v);
      if (!out.includes(s)) out.push(s);
    }
  }
  return out;
}

/**
 * The 'attachments' event: {ids, sent_to_model}.
 * @param {any} data
 * @returns {{ids: string[], sentToModel: boolean | null}}
 */
export function readAttachmentsEvent(data) {
  const d = data && typeof data === "object" ? data : {};
  const sent = d.sent_to_model === true ? true : d.sent_to_model === false ? false : null;
  return { ids: idList(d.ids ?? d.attachment_ids), sentToModel: sent };
}

/** The line under a user message's images. */
export function attachmentsStatusText(count, sentToModel) {
  if (!count) return "";
  const what = count === 1 ? "image" : `${count} images`;
  const one = count === 1;
  if (sentToModel === true) return `${one ? "Image" : what} sent to the model.`;
  if (sentToModel === false) return `${one ? "Image" : what} saved with the message, not sent to the model.`;
  return `${one ? "Image" : what} attached.`;
}

/**
 * The 'lesson' event: {lesson_id, title, created|updated}. `created` and
 * `updated` may be booleans or the action may come as {action}.
 * @param {any} data
 * @returns {{id: string, title: string, action: "created" | "updated"} | null}
 */
export function readLessonEvent(data) {
  if (!data || typeof data !== "object") return null;
  const raw = data.lesson_id ?? data.id;
  if (raw === undefined || raw === null || raw === "") return null;
  const updated = data.updated === true || data.action === "updated" || (data.created === false && data.updated !== false);
  const title = String(data.title ?? "").replace(/\s+/g, " ").trim().slice(0, 200);
  return { id: String(raw), title, action: updated ? "updated" : "created" };
}

/** The page of one lesson. */
export function lessonUrl(id) {
  return `/lessons/${encodeURIComponent(String(id))}`;
}

/** The API of one lesson (PATCH title). */
export function lessonApiUrl(id) {
  return `/api/lessons/${encodeURIComponent(String(id))}`;
}

/** "Lesson saved: <title>" / "Lesson updated: <title>". */
export function lessonText(lesson) {
  if (!lesson) return "";
  const title = lesson.title || "Untitled lesson";
  return `${lesson.action === "updated" ? "Lesson updated" : "Lesson saved"}: ${title}`;
}

const PROPOSAL_KIND_LABELS = Object.freeze({
  memory: "Memory",
  best_practice: "Best practice",
  preference: "Preference change",
  skill_draft: "Skill draft",
});

/**
 * The chat answer of a reflection turn, the same text the server stores
 * (app/agents/router.py answer_text): the summary, then the proposals. The
 * result goes through the Markdown renderer, which escapes model text.
 * @param {unknown} summary
 * @param {unknown} proposals
 */
export function reflectionAnswer(summary, proposals) {
  const parts = [];
  const head = typeof summary === "string" ? summary.trim() : "";
  if (head) parts.push(head);
  const items = Array.isArray(proposals) ? proposals.filter((p) => p && typeof p === "object") : [];
  if (items.length) {
    const lines = ["**Proposals waiting for your approval** (open the Learning page to review):"];
    for (const item of items) {
      const label = PROPOSAL_KIND_LABELS[String(item.kind)] || "Proposal";
      const title = String(item.title ?? "").replace(/\s+/g, " ").trim();
      lines.push(`- ${label}: ${title}`);
    }
    parts.push(lines.join("\n"));
  } else if (!parts.length) {
    parts.push("The reflection filed no proposals.");
  }
  return parts.join("\n\n");
}

/**
 * The no_vision warning with its one-click switch. `suggestion` may be a
 * slug string (Phase 5) or {slug, provider, label|display_name}; the switch
 * URL defaults to the Analyst override route. Only same-origin paths are
 * accepted as switch URLs.
 * @param {any} data
 */
export function readNoVision(data) {
  const d = data && typeof data === "object" ? data : {};
  const raw = d.suggestion ?? d.suggested_model ?? d.vision_model ?? null;
  let suggestion = null;
  if (typeof raw === "string" && raw.trim()) {
    suggestion = { slug: raw.trim(), provider: "", label: raw.trim() };
  } else if (raw && typeof raw === "object" && typeof raw.slug === "string" && raw.slug.trim()) {
    const slug = raw.slug.trim();
    suggestion = {
      slug,
      provider: typeof raw.provider === "string" ? raw.provider : "",
      label: String(raw.label ?? raw.display_name ?? slug).trim() || slug,
    };
  }
  // The server sends switch: {url, method, body: {role, provider, slug}};
  // switch_url is the older flat form.
  const sw = d.switch && typeof d.switch === "object" ? d.switch : null;
  const swBody = sw && sw.body && typeof sw.body === "object" ? sw.body : {};
  if (suggestion && !suggestion.provider && typeof swBody.provider === "string" && (!swBody.slug || swBody.slug === suggestion.slug)) {
    suggestion.provider = swBody.provider;
  }
  const url =
    sw && typeof sw.url === "string"
      ? sw.url
      : typeof d.switch_url === "string"
        ? d.switch_url
        : suggestion && raw && typeof raw === "object" && typeof raw.switch_url === "string"
          ? raw.switch_url
          : "";
  const switchUrl = /^\/(?!\/)[A-Za-z0-9/_.?=&%-]*$/.test(url) ? url : MODEL_OVERRIDE_URL;
  return {
    text: String(d.text || "The chosen model cannot see images."),
    attachmentIds: idList(d.attachment_ids ?? d.ids),
    suggestion,
    switchUrl,
  };
}

/** The JSON body that makes the suggested model the Analyst's model. */
export function switchBody(suggestion) {
  const body = { role: "analyst", slug: suggestion.slug };
  if (suggestion.provider) body.provider = suggestion.provider;
  return body;
}
