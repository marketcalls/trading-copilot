// The Workspace's underlying / current-month line (decision 15).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { contractEntries } from "../../app/static/js/workspace/contract.js";

const NIFTY = {
  pair: {
    base: "NIFTY",
    viewing: "underlying",
    underlying: { symbol: "NIFTY", exchange: "NSE_INDEX" },
    contract: {
      symbol: "NIFTY29DEC26FUT",
      exchange: "NFO",
      expiry: "2026-12-29",
      expiry_label: "29-DEC-26",
      expires_today: false,
      kind: "future",
    },
    note: null,
  },
};

test("the underlying chart shows itself and links the current month", () => {
  const { entries, note } = contractEntries(NIFTY, { symbol: "NIFTY", exchange: "NSE_INDEX" });
  assert.equal(note, "");
  assert.deepEqual(
    entries.map((e) => [e.role, e.label, `${e.exchange}:${e.symbol}`, e.current, e.detail]),
    [
      ["underlying", "Underlying", "NSE_INDEX:NIFTY", true, ""],
      ["contract", "Current month", "NFO:NIFTY29DEC26FUT", false, "expires 29-DEC-26"],
    ],
  );
});

test("the contract chart links back to the underlying", () => {
  const { entries } = contractEntries(NIFTY, { symbol: "NIFTY29DEC26FUT", exchange: "NFO" });
  assert.deepEqual(entries.map((e) => e.current), [false, true]);
});

test("expiry day and perpetuals say so", () => {
  const today = structuredClone(NIFTY);
  today.pair.contract.expires_today = true;
  assert.match(contractEntries(today, { symbol: "NIFTY", exchange: "NSE_INDEX" }).entries[1].detail, /expires today/);
  const perp = {
    pair: {
      base: "BTCUSD",
      underlying: null,
      contract: { symbol: "BTCUSDFUT", exchange: "CRYPTO", kind: "perpetual", expiry: null },
      note: null,
    },
  };
  const [only] = contractEntries(perp, { symbol: "BTCUSD", exchange: "CRYPTO" }).entries;
  assert.equal(only.label, "Current contract");
  assert.equal(only.detail, "perpetual");
});

test("no pair, no future or a malformed answer shows nothing", () => {
  const here = { symbol: "SBIN", exchange: "BSE" };
  assert.deepEqual(contractEntries({ pair: null, error: "x" }, here).entries, []);
  assert.deepEqual(contractEntries(null, here).entries, []);
  const none = { pair: { underlying: { symbol: "SBIN", exchange: "BSE" }, contract: null, note: "No listed future." } };
  assert.deepEqual(contractEntries(none, here), { entries: [], note: "No listed future." });
  const hostile = { pair: { contract: { symbol: "<img src=x>", exchange: "NFO" } } };
  assert.deepEqual(contractEntries(hostile, here).entries, []);
});
