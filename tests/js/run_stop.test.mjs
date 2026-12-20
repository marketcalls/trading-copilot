// Unit tests for the Stop of server-side runs (app/static/js/learning/stop.js),
// used by the Learning page's Reflection run and the Skills page's builder.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import { RunStopper, activeRunIdFrom } from "../../app/static/js/learning/stop.js";

function harness({ active = null, stopAnswer = { stopped: true }, stopFails = false } = {}) {
  const log = { stops: [], aborts: 0, lookups: 0, timers: [], cleared: [] };
  const stopper = new RunStopper({
    stop: async (id) => {
      log.stops.push(id);
      if (stopFails) throw new Error("network down");
      return stopAnswer;
    },
    lookupActive: async () => {
      log.lookups += 1;
      return active;
    },
    abort: () => {
      log.aborts += 1;
    },
    setTimer: (fn, ms) => {
      log.timers.push({ fn, ms });
      return log.timers.length;
    },
    clearTimer: (handle) => log.cleared.push(handle),
  });
  return { stopper, log };
}

test("with the run id known, Stop asks the server and does not cut the stream", async () => {
  const { stopper, log } = harness();
  stopper.setRunId("run-1");
  assert.equal(await stopper.request(), "stopping");
  assert.deepEqual(log.stops, ["run-1"]);
  assert.equal(log.aborts, 0);
  assert.equal(log.lookups, 0);
});

test("before the id arrives, the active run is looked up and stopped", async () => {
  const { stopper, log } = harness({ active: "run-7" });
  assert.equal(await stopper.request(), "stopping");
  assert.deepEqual(log.stops, ["run-7"]);
  assert.equal(log.aborts, 0);
});

test("a stop pressed before the server named the run is sent once the id arrives", async () => {
  const { stopper, log } = harness({ active: null });
  assert.equal(await stopper.request(), "waiting");
  assert.deepEqual(log.stops, []);
  assert.equal(log.timers.length, 1);
  assert.equal(await stopper.setRunId("run-9"), "stopping");
  assert.deepEqual(log.stops, ["run-9"]);
  assert.deepEqual(log.cleared, [1], "the fallback timer is cancelled");
  assert.equal(log.aborts, 0);
  // A later event with the same id sends nothing more.
  assert.equal(stopper.setRunId("run-9"), null);
  assert.deepEqual(log.stops, ["run-9"]);
});

test("when no run ever appears, the stream is cut as a last resort", async () => {
  const { stopper, log } = harness({ active: null });
  await stopper.request();
  log.timers[0].fn();
  assert.equal(log.aborts, 1);
  assert.deepEqual(log.stops, []);
});

test("a failed stop call cuts the stream", async () => {
  const { stopper, log } = harness({ stopFails: true });
  stopper.setRunId("run-2");
  assert.equal(await stopper.request(), "aborted");
  assert.equal(log.aborts, 1);
});

test("a run that already ended is not aborted (its stream ends by itself)", async () => {
  const { stopper, log } = harness({ stopAnswer: { stopped: false } });
  stopper.setRunId("run-3");
  assert.equal(await stopper.request(), "finished");
  assert.equal(log.aborts, 0);
});

test("pressing Stop twice sends one stop", async () => {
  const { stopper, log } = harness();
  stopper.setRunId("run-4");
  await stopper.request();
  assert.equal(await stopper.request(), "stopping");
  assert.deepEqual(log.stops, ["run-4"]);
});

test("a failing lookup falls back to waiting for the id", async () => {
  const stops = [];
  const stopper = new RunStopper({
    stop: async (id) => {
      stops.push(id);
      return { stopped: true };
    },
    lookupActive: async () => {
      throw new Error("offline");
    },
    abort: () => {},
    setTimer: () => 1,
    clearTimer: () => {},
  });
  assert.equal(await stopper.request(), "waiting");
  await stopper.setRunId("run-5");
  assert.deepEqual(stops, ["run-5"]);
});

test("activeRunIdFrom reads the runs list answer", () => {
  assert.equal(activeRunIdFrom({ runs: [], active: "abc_1-2" }), "abc_1-2");
  assert.equal(activeRunIdFrom({ runs: [], active: null }), null);
  assert.equal(activeRunIdFrom({ active: "../x" }), null);
  assert.equal(activeRunIdFrom(null), null);
});
