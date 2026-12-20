// Unit tests for the Phase 9 chat persona picker helpers (no DOM).
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  optionLabel,
  personaBody,
  personaUrl,
  readPersonas,
  readSessionPersona,
} from "../../app/static/js/personas/picker.js";

test("persona URL encodes the session id", () => {
  assert.equal(personaUrl("a b/c"), "/api/chat/sessions/a%20b%2Fc/persona");
});

test("persona body sends a string id or null", () => {
  assert.deepEqual(personaBody("p1"), { persona_id: "p1" });
  assert.deepEqual(personaBody(""), { persona_id: null });
  assert.deepEqual(personaBody(undefined), { persona_id: null });
  assert.deepEqual(personaBody(5), { persona_id: null });
});

test("readPersonas keeps well-formed items and finds the default", () => {
  const body = {
    personas: [
      { id: "d", name: "Analyst (default)", is_default: true },
      { id: "s", name: "Swing coach", is_default: false },
      { id: 3, name: "bad id" },
      null,
      { id: "x" },
    ],
  };
  const { personas, defaultId } = readPersonas(body);
  assert.deepEqual(
    personas.map((p) => p.id),
    ["d", "s"],
  );
  assert.equal(defaultId, "d");
  assert.equal(readPersonas({ ...body, default_id: "s" }).defaultId, "s");
  assert.deepEqual(readPersonas(null), { personas: [], defaultId: null });
});

test("readSessionPersona reads the top level or the nested session", () => {
  assert.equal(readSessionPersona({ persona_id: "p1" }), "p1");
  assert.equal(readSessionPersona({ session: { persona_id: "p2" } }), "p2");
  assert.equal(readSessionPersona({ persona_id: null }), null);
  assert.equal(readSessionPersona("nope"), null);
});

test("the default persona is labelled in the picker", () => {
  assert.equal(optionLabel({ name: "Analyst", isDefault: true }), "Analyst (default)");
  assert.equal(optionLabel({ name: "Coach", isDefault: false }), "Coach");
});
