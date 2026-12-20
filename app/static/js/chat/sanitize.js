// Allow-list copy of parsed HTML into the page.
//
// Markup reaches the chat from two places: render.js (model text, escaped
// first) and the server's block fragments (Jinja-escaped tables, tiles and
// chart containers). Neither is put in with innerHTML. The string is parsed
// with DOMParser into an inert document (no scripts run, no images load) and
// only allow-listed elements and attributes are rebuilt in the live page, so
// a missed escape upstream still cannot add a script, an event handler, a
// style attribute, a form or a javascript: link.
//
// The walker only needs nodeType, tagName, attributes and childNodes from the
// source and createElement / createTextNode from the target document, so it
// is unit tested under node with plain objects (tests/js/chat_blocks.test.mjs).

const TEXT_NODE = 3;
const ELEMENT_NODE = 1;

/** Elements removed with everything inside them. */
const DROP_WITH_CONTENT = new Set([
  "script",
  "style",
  "iframe",
  "frame",
  "frameset",
  "object",
  "embed",
  "applet",
  "template",
  "noscript",
  "link",
  "meta",
  "base",
  "form",
  "input",
  "textarea",
  "select",
  "option",
  "svg",
  "math",
  "img",
  "video",
  "audio",
  "source",
  "picture",
  "canvas",
]);

const COMMON_ATTRS = ["class", "title", "role"];

/**
 * @typedef {{tags: Record<string, string[]>, allowData?: boolean, allowAria?: boolean}} Policy
 */

/** @type {Policy} */
export const MARKDOWN_POLICY = {
  tags: {
    p: ["class"],
    br: [],
    strong: [],
    em: [],
    code: [],
    pre: [],
    ul: [],
    ol: [],
    li: [],
    h4: ["class"],
    section: ["class"],
    span: ["class", "title", "data-ref"],
  },
  allowData: false,
  allowAria: false,
};

const BLOCK_TAGS = [
  "div",
  "span",
  "p",
  "br",
  "strong",
  "em",
  "small",
  "code",
  "pre",
  "ul",
  "ol",
  "li",
  "dl",
  "dt",
  "dd",
  "h3",
  "h4",
  "h5",
  "section",
  "header",
  "footer",
  "figure",
  "figcaption",
  "table",
  "caption",
  "colgroup",
  "col",
  "thead",
  "tbody",
  "tfoot",
  "tr",
  "th",
  "td",
  "time",
];

/** @type {Policy} */
export const BLOCK_POLICY = {
  tags: {
    ...Object.fromEntries(BLOCK_TAGS.map((t) => [t, COMMON_ATTRS])),
    th: [...COMMON_ATTRS, "scope", "colspan", "rowspan", "abbr"],
    td: [...COMMON_ATTRS, "colspan", "rowspan"],
    col: [...COMMON_ATTRS, "span"],
    time: [...COMMON_ATTRS, "datetime"],
    button: [...COMMON_ATTRS, "type", "disabled"],
    a: [...COMMON_ATTRS, "href"],
  },
  allowData: true,
  allowAria: true,
};

/**
 * A link target we keep: same-origin paths only ("/workspace?..."), never a
 * scheme, a protocol-relative "//host" or a backslash trick.
 * @param {string} value
 */
export function isSafeHref(value) {
  const v = String(value || "").trim();
  return /^\/(?![/\\])[^\s\\]*$/.test(v);
}

/**
 * @param {string} tag lower-case tag name
 * @param {string} name lower-case attribute name
 * @param {string} value
 * @param {Policy} policy
 */
export function attributeAllowed(tag, name, value, policy) {
  if (name.startsWith("on") || name === "style" || name === "srcdoc") return false;
  if (name === "href") return tag === "a" && isSafeHref(value);
  if (name === "type") return tag === "button" && value === "button";
  if (policy.allowData && /^data-[a-z0-9-]+$/.test(name)) return true;
  if (policy.allowAria && /^aria-[a-z]+$/.test(name)) return true;
  const allowed = policy.tags[tag];
  return Boolean(allowed && allowed.includes(name));
}

/**
 * Copy the allowed part of `source`'s children into `target`.
 * @param {{childNodes: ArrayLike<any>}} source
 * @param {{append: (node: any) => void}} target
 * @param {Policy} policy
 * @param {{createElement: (tag: string) => any, createTextNode: (text: string) => any}} doc
 * @param {number} [depth]
 */
export function copyAllowed(source, target, policy, doc, depth = 0) {
  // Deep nesting is either a bug or an attack on the renderer.
  if (depth > 64) return;
  const children = Array.from(source.childNodes || []);
  for (const node of children) {
    if (node.nodeType === TEXT_NODE) {
      target.append(doc.createTextNode(node.nodeValue ?? node.textContent ?? ""));
      continue;
    }
    if (node.nodeType !== ELEMENT_NODE) continue;
    const tag = String(node.tagName || "").toLowerCase();
    if (DROP_WITH_CONTENT.has(tag)) continue;
    if (!Object.prototype.hasOwnProperty.call(policy.tags, tag)) {
      // Unknown wrapper: keep its text and allowed children, lose the tag.
      copyAllowed(node, target, policy, doc, depth + 1);
      continue;
    }
    const el = doc.createElement(tag);
    for (const attr of Array.from(node.attributes || [])) {
      const name = String(attr.name).toLowerCase();
      const value = String(attr.value ?? "");
      if (attributeAllowed(tag, name, value, policy)) el.setAttribute(name, value);
    }
    if (tag === "button" && !el.getAttribute?.("type")) el.setAttribute("type", "button");
    if (tag === "a") el.setAttribute("rel", "noopener");
    copyAllowed(node, el, policy, doc, depth + 1);
    target.append(el);
  }
}

/**
 * Replace `target`'s content with the allowed part of an HTML string.
 * Browser only (DOMParser).
 * @param {Element} target
 * @param {string} html
 * @param {Policy} policy
 */
export function setSanitizedHtml(target, html, policy) {
  const parsed = new DOMParser().parseFromString(`<!doctype html><body>${html}</body>`, "text/html");
  const fragment = target.ownerDocument.createDocumentFragment();
  copyAllowed(parsed.body, fragment, policy, target.ownerDocument);
  target.replaceChildren(fragment);
}
