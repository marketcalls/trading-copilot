// The underlying and its current-month contract (docs/phase0-research.md,
// decision 15): for a derivatives instrument the Workspace shows both, and
// a link switches the chart between them. The server resolves the pair
// through the read-only gateway (GET /api/contracts/current-month); this
// module only turns its answer into what the line shows. Pure: no DOM, so
// node tests cover it.

/**
 * @typedef {{symbol: string, exchange: string}} Instrument
 * @typedef {{symbol: string, exchange: string, expiry: string | null, expiry_label: string | null,
 *   expires_today: boolean, kind: string}} Contract
 * @typedef {{base: string, viewing: string, underlying: Instrument | null,
 *   contract: Contract | null, note: string | null}} Pair
 * @typedef {{role: "underlying" | "contract", label: string, symbol: string, exchange: string,
 *   detail: string, current: boolean}} Entry
 */

const SYMBOL = /^[A-Z0-9&._-]{1,64}$/;
const EXCHANGE = /^[A-Z_]{2,16}$/;

/** @param {unknown} value @returns {Instrument | null} */
function instrument(value) {
  if (!value || typeof value !== "object") return null;
  const v = /** @type {any} */ (value);
  const symbol = String(v.symbol ?? "").toUpperCase();
  const exchange = String(v.exchange ?? "").toUpperCase();
  return SYMBOL.test(symbol) && EXCHANGE.test(exchange) ? { symbol, exchange } : null;
}

/**
 * The entries of the contract line for the chart on ``current``, or [] when
 * there is nothing to show (no rule applies, or no listed future).
 * @param {unknown} body the endpoint's answer, {pair, error?}
 * @param {Instrument} current the chart's instrument
 * @returns {{entries: Entry[], note: string}}
 */
export function contractEntries(body, current) {
  const pair = body && typeof body === "object" ? /** @type {any} */ (body).pair : null;
  if (!pair || typeof pair !== "object") return { entries: [], note: "" };
  const note = typeof pair.note === "string" ? pair.note.slice(0, 200) : "";
  const contract = instrument(pair.contract);
  if (!contract) return { entries: [], note };
  const here = `${current.exchange}:${current.symbol}`.toUpperCase();
  /** @type {Entry[]} */
  const entries = [];
  const underlying = instrument(pair.underlying);
  if (underlying) {
    entries.push({
      role: "underlying",
      label: "Underlying",
      ...underlying,
      detail: "",
      current: `${underlying.exchange}:${underlying.symbol}` === here,
    });
  }
  const c = /** @type {any} */ (pair.contract);
  const perpetual = c.kind === "perpetual";
  const expiry = typeof c.expiry_label === "string" && c.expiry_label ? c.expiry_label : String(c.expiry || "");
  let detail = perpetual ? "perpetual" : expiry ? `expires ${expiry}` : "";
  if (c.expires_today === true) detail = "expires today; the next month is current after its session closes";
  entries.push({
    role: "contract",
    label: perpetual ? "Current contract" : "Current month",
    ...contract,
    detail,
    // A bare base on a futures exchange (NFO:NIFTY) is a request for the
    // contract, so neither entry is "current" there and both stay links.
    current: `${contract.exchange}:${contract.symbol}` === here,
  });
  return { entries, note };
}
