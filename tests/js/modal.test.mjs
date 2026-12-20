// Unit tests for the shared confirmation modal (app/static/js/modal.js).
// The DOM is a small fake: enough for the controller's calls, no browser.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DEFAULTS,
  confirmOptionsFrom,
  createConfirmModal,
  handleHtmxConfirm,
  normaliseOptions,
} from "../../app/static/js/modal.js";

class FakeEl {
  constructor(doc, attrs = {}) {
    this.doc = doc;
    this.attrs = { ...attrs };
    this.listeners = {};
    this.textContent = "";
    this.isConnected = true;
    const classes = new Set();
    this.classes = classes;
    this.classList = {
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
      contains: (name) => classes.has(name),
    };
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, extra = {}) {
    const event = {
      type,
      target: this,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...extra,
    };
    for (const fn of this.listeners[type] || []) fn(event);
    return event;
  }
  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }
  hasAttribute(name) {
    return name in this.attrs;
  }
  toggleAttribute(name, on) {
    if (on) this.attrs[name] = "";
    else delete this.attrs[name];
  }
  focus() {
    this.doc.activeElement = this;
  }
}

function setup() {
  const doc = { activeElement: null };
  const title = new FakeEl(doc);
  const body = new FakeEl(doc);
  const confirm = new FakeEl(doc);
  const cancel = new FakeEl(doc);
  const dialog = new FakeEl(doc);
  dialog.open = false;
  dialog.showModal = () => {
    dialog.open = true;
  };
  dialog.close = () => {
    dialog.open = false;
    // Like a browser: the close event is queued, not fired at once.
    queueMicrotask(() => dialog.dispatch("close"));
  };
  const parts = { title, body, confirm, cancel };
  dialog.querySelector = (selector) => {
    const match = /^\[data-modal-([a-z]+)\]$/.exec(selector);
    return match ? parts[match[1]] : null;
  };
  dialog.querySelectorAll = () => [cancel, confirm];
  const opener = new FakeEl(doc);
  opener.focus();
  const modal = createConfirmModal(dialog, { doc });
  return { doc, dialog, title, body, confirm, cancel, opener, modal };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

test("Confirm resolves true; focus starts on Cancel and returns to the opener", async () => {
  const ui = setup();
  const answer = ui.modal.open({ title: "Delete this lesson?", body: "Messages stay.", confirmLabel: "Delete lesson" });
  assert.equal(ui.dialog.open, true);
  assert.equal(ui.doc.activeElement, ui.cancel);
  assert.equal(ui.title.textContent, "Delete this lesson?");
  assert.equal(ui.body.textContent, "Messages stay.");
  assert.equal(ui.confirm.textContent, "Delete lesson");
  assert.equal(ui.confirm.classList.contains("btn-danger"), true);
  ui.confirm.dispatch("click");
  assert.equal(await answer, true);
  assert.equal(ui.dialog.open, false);
  assert.equal(ui.doc.activeElement, ui.opener);
  assert.equal(ui.modal.isOpen(), false);
});

test("Cancel, Esc and a backdrop click all resolve false", async () => {
  const ui = setup();
  let answer = ui.modal.open({ title: "A?" });
  ui.cancel.dispatch("click");
  assert.equal(await answer, false);

  answer = ui.modal.open({ title: "B?" });
  const esc = ui.dialog.dispatch("cancel");
  assert.equal(esc.defaultPrevented, true);
  assert.equal(await answer, false);
  assert.equal(ui.doc.activeElement, ui.opener);

  answer = ui.modal.open({ title: "C?" });
  ui.dialog.dispatch("click", { target: ui.title });
  assert.equal(ui.modal.isOpen(), true, "a click inside the box keeps it open");
  ui.dialog.dispatch("click", { target: ui.dialog });
  assert.equal(await answer, false);
});

test("a second question cancels the first; the queued close event does not cancel the second", async () => {
  const ui = setup();
  const first = ui.modal.open({ title: "First?" });
  const second = ui.modal.open({ title: "Second?" });
  assert.equal(await first, false);
  await tick();
  assert.equal(ui.modal.isOpen(), true);
  assert.equal(ui.title.textContent, "Second?");
  ui.confirm.dispatch("click");
  assert.equal(await second, true);
});

test("closing the dialog another way never leaves the promise pending", async () => {
  const ui = setup();
  const answer = ui.modal.open({ title: "X?" });
  ui.dialog.close();
  assert.equal(await answer, false);
});

test("Tab and Shift+Tab stay inside the dialog", () => {
  const ui = setup();
  ui.modal.open({ title: "Trap?" });
  ui.confirm.focus();
  const forward = ui.dialog.dispatch("keydown", { key: "Tab", shiftKey: false });
  assert.equal(forward.defaultPrevented, true);
  assert.equal(ui.doc.activeElement, ui.cancel);
  const back = ui.dialog.dispatch("keydown", { key: "Tab", shiftKey: true });
  assert.equal(back.defaultPrevented, true);
  assert.equal(ui.doc.activeElement, ui.confirm);
  ui.cancel.dispatch("click");
});

test("a non-destructive confirmation gets the primary style", () => {
  const ui = setup();
  ui.modal.open({ title: "Import?", danger: false });
  assert.equal(ui.confirm.classList.contains("btn-primary"), true);
  assert.equal(ui.confirm.classList.contains("btn-danger"), false);
  ui.cancel.dispatch("click");
});

test("text is set as text and capped; defaults fill gaps", () => {
  const options = normaliseOptions({ title: "  ", body: "x".repeat(2000) });
  assert.equal(options.title, DEFAULTS.title);
  assert.equal(options.body.length, 600);
  assert.ok(options.body.endsWith("..."));
  assert.equal(options.confirmLabel, "Confirm");
  assert.equal(options.danger, true);
  const ui = setup();
  ui.modal.open({ title: "<img src=x onerror=1>" });
  assert.equal(ui.title.textContent, "<img src=x onerror=1>");
  ui.cancel.dispatch("click");
});

test("hx-confirm questions are split into a title and a body; data attributes win", () => {
  const plain = confirmOptionsFrom(null, "Delete this lesson? The chat messages and images stay.");
  assert.equal(plain.title, "Delete this lesson?");
  assert.equal(plain.body, "The chat messages and images stay.");
  const short = confirmOptionsFrom(null, "Delete the stored OpenAI API key?");
  assert.equal(short.title, "Delete the stored OpenAI API key?");
  assert.equal(short.body, "");
  const el = new FakeEl({}, {
    "data-confirm-title": "Sign out?",
    "data-confirm-label": "Sign out",
    "data-confirm-danger": "false",
  });
  const custom = confirmOptionsFrom(el, "Sign out of ChatGPT? The copilot stops.");
  assert.equal(custom.title, "Sign out?");
  assert.equal(custom.body, "Sign out of ChatGPT? The copilot stops.");
  assert.equal(custom.confirmLabel, "Sign out");
  assert.equal(custom.danger, false);
});

function htmxEvent(question, elt = null) {
  const calls = [];
  const event = {
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    detail: { question, elt, issueRequest: (skip) => calls.push(skip) },
  };
  return { event, calls };
}

test("htmx:confirm without hx-confirm is left alone", () => {
  const { event, calls } = htmxEvent(null);
  let asked = false;
  const taken = handleHtmxConfirm(event, async () => {
    asked = true;
    return true;
  });
  assert.equal(taken, false);
  assert.equal(event.defaultPrevented, false);
  assert.equal(asked, false);
  assert.deepEqual(calls, []);
});

test("htmx:confirm issues the request only after Confirm", async () => {
  const yes = htmxEvent("Delete the stored OpenAlgo API key? Fetches stop.");
  let seen = null;
  assert.equal(
    handleHtmxConfirm(yes.event, async (options) => {
      seen = options;
      return true;
    }),
    true,
  );
  assert.equal(yes.event.defaultPrevented, true);
  assert.deepEqual(yes.calls, [], "nothing is sent before the answer");
  await tick();
  assert.deepEqual(yes.calls, [true], "issueRequest(true) skips htmx's own confirm");
  assert.equal(seen.title, "Delete the stored OpenAlgo API key?");

  const no = htmxEvent("Sign out?");
  handleHtmxConfirm(no.event, async () => false);
  await tick();
  assert.equal(no.event.defaultPrevented, true);
  assert.deepEqual(no.calls, []);
});
