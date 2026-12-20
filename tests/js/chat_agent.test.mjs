// Which agent wrote an answer: the chat header names it so a Research answer
// (no drawings) is never mistaken for the Analyst's.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { AGENT_LABELS, agentLabel, readAgent, readMessage } from "../../app/static/js/chat/format.js";

test("known agents keep their name and get their label", () => {
  assert.equal(readAgent("research"), "research");
  assert.equal(agentLabel("research"), "Research");
  assert.equal(agentLabel("reflection"), "Reflection");
  assert.equal(agentLabel("skill_builder"), "Skill builder");
  assert.equal(agentLabel("analyst"), "Analyst");
});

test("anything unknown or missing is the Analyst's", () => {
  for (const value of [undefined, null, "", "toString", "__proto__", 3, "<b>x</b>"]) {
    assert.equal(readAgent(value), "analyst");
    assert.equal(agentLabel(value), "Analyst");
  }
  assert.ok(Object.isFrozen(AGENT_LABELS));
});

test("a stored message carries its agent for the history view", () => {
  assert.equal(readMessage({ role: "assistant", agent: "research", text: "x" }).agent, "research");
  assert.equal(readMessage({ role: "assistant", text: "x" }).agent, "analyst");
});
