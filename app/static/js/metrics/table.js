// Sortable comparison tables on the Learning dashboard.
//
// The server renders the rows (escaped by Jinja) and puts each sortable
// cell's raw value in data-sort-value; a column header holds a button with
// data-sort-key and data-sort-type ("number" or "text"). Sorting only
// reorders the existing row elements: no markup is built from text here.
//
// Blank values ("no data") always sort last, in both directions, so a model
// with no reviews never looks like the best or the worst one.

/**
 * Parse a data-sort-value: a finite number, or null for blank or junk.
 * @param {unknown} raw
 */
export function parseNumber(raw) {
  if (raw === null || raw === undefined) return null;
  const text = String(raw).trim();
  if (!text) return null;
  const n = Number(text);
  return Number.isFinite(n) ? n : null;
}

/**
 * Compare two raw cell values. Blanks go last whatever the direction.
 * @param {unknown} a
 * @param {unknown} b
 * @param {"number" | "text"} type
 * @param {"asc" | "desc"} dir
 */
export function compareValues(a, b, type, dir) {
  const sign = dir === "desc" ? -1 : 1;
  if (type === "number") {
    const x = parseNumber(a);
    const y = parseNumber(b);
    if (x === null && y === null) return 0;
    if (x === null) return 1;
    if (y === null) return -1;
    return (x - y) * sign;
  }
  const x = String(a ?? "").trim();
  const y = String(b ?? "").trim();
  if (!x && !y) return 0;
  if (!x) return 1;
  if (!y) return -1;
  return x.localeCompare(y, undefined, { sensitivity: "base", numeric: true }) * sign;
}

/**
 * Rows ({values: {key: raw}, index}) sorted by one key; ties keep their original order.
 * @template {{values: Record<string, unknown>, index: number}} R
 * @param {R[]} rows
 * @param {string} key
 * @param {"number" | "text"} type
 * @param {"asc" | "desc"} dir
 * @returns {R[]}
 */
export function sortRows(rows, key, type, dir) {
  return [...rows].sort((r1, r2) => compareValues(r1.values[key], r2.values[key], type, dir) || r1.index - r2.index);
}

/**
 * The next direction for a header: numbers start high first (best rate on top), text A to Z.
 * @param {string | null} current "ascending" | "descending" | "none" | null
 * @param {"number" | "text"} type
 */
export function nextDirection(current, type) {
  if (current === "ascending") return "desc";
  if (current === "descending") return "asc";
  return type === "number" ? "desc" : "asc";
}

/**
 * Wire the sort buttons of one table.
 * @param {HTMLTableElement} table
 */
export function attachSort(table) {
  const body = table.tBodies[0];
  if (!body) return;
  const original = Array.from(body.rows);
  table.querySelectorAll("button[data-sort-key]").forEach((button) => {
    button.addEventListener("click", () => {
      const key = button.dataset.sortKey || "";
      const type = button.dataset.sortType === "text" ? "text" : "number";
      const th = button.closest("th");
      const dir = nextDirection(th ? th.getAttribute("aria-sort") : null, type);
      const rows = original.map((tr, index) => {
        const cell = tr.querySelector(`[data-sort-key="${CSS.escape(key)}"]`);
        return { tr, index, values: { [key]: cell ? cell.getAttribute("data-sort-value") : null } };
      });
      for (const r of sortRows(rows, key, type, dir)) body.append(r.tr);
      table.querySelectorAll("thead th").forEach((h) => h.setAttribute("aria-sort", "none"));
      if (th) th.setAttribute("aria-sort", dir === "asc" ? "ascending" : "descending");
    });
  });
}
