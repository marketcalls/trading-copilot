// Tiny DOM builder. Every string goes in through textContent or a plain
// attribute, never innerHTML, so agent and user text is always inert.

/**
 * @param {string} tag
 * @param {Record<string, unknown>} [attrs] `class`, `text`, `dataset`, `on<event>` handlers, other attributes
 * @param {(Node | string | null | undefined | false)[]} [children]
 */
export function h(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = String(value);
    else if (key === "text") node.textContent = String(value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), /** @type {EventListener} */ (value));
    } else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

/** Remove every child of a node. */
export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

/** Tell the HTMX annotation panel (and every chart on the page) to refresh. */
export function announceAnnotationsChanged(detail = {}) {
  document.body.dispatchEvent(new CustomEvent("copilot:annotations-changed", { detail }));
}

/**
 * Tell the workspace that the pinned indicators changed elsewhere (the
 * Analyst added or removed one): it reloads the list and re-plots.
 * @param {Record<string, unknown>} [detail]
 */
export function announceIndicatorsChanged(detail = {}) {
  document.body.dispatchEvent(new CustomEvent("copilot:indicators-changed", { detail }));
}

/**
 * A short status message in the workspace status line.
 * @param {string} text
 * @param {"info" | "error"} [kind]
 */
export function showMessage(text, kind = "info") {
  const box = document.getElementById("ws-message");
  if (!box) return;
  box.textContent = text;
  box.classList.toggle("text-red-600", kind === "error");
  box.classList.toggle("dark:text-red-400", kind === "error");
  box.classList.toggle("muted", kind !== "error");
}
