// Unit tests for the Phase 6 chat helpers: attachment pre-checks (magic
// bytes, limits), clipboard and drop handling, upload and message payloads,
// Teach mode, the 'attachments' and 'lesson' events, the no_vision switch,
// the lightbox URL guard and the "estimated from image" drawing label.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DEFAULT_LIMITS,
  attachmentMeta,
  buildMessageBody,
  buildUploadForm,
  displayName,
  dragHasFiles,
  filesFromTransfer,
  formatBytes,
  istDate,
  istDateToEpoch,
  linksFromContext,
  precheckFile,
  readAttachment,
  readLimits,
  readUploadResponse,
  sniffImageType,
  transferHasText,
} from "../../app/static/js/chat/attach.js";
import { isAllowedImageUrl, stepIndex } from "../../app/static/js/chat/lightbox.js";
import {
  MODEL_OVERRIDE_URL,
  attachmentsStatusText,
  lessonApiUrl,
  lessonText,
  lessonUrl,
  readAttachmentsEvent,
  readLessonEvent,
  readNoVision,
  switchBody,
} from "../../app/static/js/chat/render.js";
import { readMessage } from "../../app/static/js/chat/format.js";
import { TEACH_PLACEHOLDER, readTeachMode, teachBody, teachUrl } from "../../app/static/js/chat/teach.js";
import { ESTIMATED_IMAGE_TEXT, annotationToNative, isEstimatedFromImage } from "../../app/static/js/workspace/native.js";

const MB = 1024 * 1024;
const bytes = (...xs) => Uint8Array.from(xs);
const ascii = (s) => [...s].map((c) => c.charCodeAt(0));

// --- magic bytes -------------------------------------------------------------

test("sniffImageType recognises PNG, JPEG, WEBP and HEIC from their bytes", () => {
  assert.equal(sniffImageType(bytes(0x89, ...ascii("PNG"), 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0)), "png");
  assert.equal(sniffImageType(bytes(0xff, 0xd8, 0xff, 0xe0, 0, 0)), "jpeg");
  assert.equal(sniffImageType(bytes(...ascii("RIFF"), 1, 2, 3, 4, ...ascii("WEBP"))), "webp");
  assert.equal(sniffImageType(bytes(0, 0, 0, 24, ...ascii("ftyp"), ...ascii("heic"))), "heic");
  assert.equal(sniffImageType(bytes(0, 0, 0, 24, ...ascii("ftyp"), ...ascii("mif1"))), "heic");
});

test("sniffImageType refuses everything else, whatever it claims to be", () => {
  assert.equal(sniffImageType(bytes(...ascii("GIF89a"), 0, 0, 0, 0, 0, 0)), null);
  assert.equal(sniffImageType(bytes(...ascii("<svg xmlns="))), null);
  assert.equal(sniffImageType(bytes(...ascii("%PDF-1.7    "))), null);
  assert.equal(sniffImageType(bytes(...ascii("RIFF"), 1, 2, 3, 4, ...ascii("WAVE"))), null);
  assert.equal(sniffImageType(bytes(0, 0, 0, 24, ...ascii("ftyp"), ...ascii("mp42"))), null);
  assert.equal(sniffImageType(bytes(0x89, 0x50)), null);
  assert.equal(sniffImageType(bytes()), null);
  assert.equal(sniffImageType(null), null);
});

// --- limits ------------------------------------------------------------------

test("readLimits reads the server JSON, data attributes, or falls back", () => {
  assert.deepEqual(readLimits(null), { ...DEFAULT_LIMITS });
  assert.deepEqual(readLimits({ per_file_mb: 5, per_message: 3, total_mb: 12, max_pixels: 1000 }), {
    perFileMB: 5,
    perMessage: 3,
    totalMB: 12,
    maxPixels: 1000,
  });
  assert.deepEqual(readLimits({ upload_limits: { per_file_mb: "2" } }).perFileMB, 2);
  // The server's own names (app/services/attachments/limits.py).
  assert.deepEqual(readLimits({ max_file_mb: 10, max_files_per_message: 6, max_total_mb: 30, max_pixels: 40_000_000, llm_max_side: 2048 }), {
    perFileMB: 10,
    perMessage: 6,
    totalMB: 30,
    maxPixels: 40_000_000,
  });
  // DOMStringMap from data-upload-* attributes: strings, empty when unset.
  const ds = { uploadPerFileMb: "8", uploadPerMessage: "4", uploadTotalMb: "", uploadMaxPixels: "abc" };
  const limits = readLimits(ds);
  assert.equal(limits.perFileMB, 8);
  assert.equal(limits.perMessage, 4);
  assert.equal(limits.totalMB, DEFAULT_LIMITS.totalMB);
  assert.equal(limits.maxPixels, DEFAULT_LIMITS.maxPixels);
  assert.equal(readLimits({ per_file_mb: -1, per_message: 0 }).perFileMB, DEFAULT_LIMITS.perFileMB);
});

test("precheckFile enforces type, size, count, total and pixels", () => {
  const limits = { perFileMB: 4, perMessage: 2, totalMB: 6, maxPixels: 1_000_000 };
  const empty = { count: 0, totalBytes: 0 };
  assert.deepEqual(precheckFile({ name: "a.png", size: MB, kind: "png" }, empty, limits), { ok: true });
  assert.equal(precheckFile({ name: "a.gif", size: MB, kind: null }, empty, limits).code, "bad_type");
  assert.equal(precheckFile({ name: "a.png", size: 0, kind: "png" }, empty, limits).code, "empty");
  assert.equal(precheckFile({ name: "a.png", size: 5 * MB, kind: "png" }, empty, limits).code, "too_large");
  assert.equal(precheckFile({ name: "a.png", size: MB, kind: "png" }, { count: 2, totalBytes: 0 }, limits).code, "too_many");
  assert.equal(precheckFile({ name: "a.png", size: 3 * MB, kind: "png" }, { count: 1, totalBytes: 4 * MB }, limits).code, "total_too_large");
  assert.equal(precheckFile({ name: "a.png", size: MB, kind: "png", pixels: 2_000_000 }, empty, limits).code, "too_many_pixels");
  // Unknown pixels (HEIC the browser cannot decode) is left to the server.
  assert.deepEqual(precheckFile({ name: "a.heic", size: MB, kind: "heic", pixels: null }, empty, limits), { ok: true });
  const msg = precheckFile({ name: "C:\\fake\\path\\big.png", size: 5 * MB, kind: "png" }, empty, limits).message;
  assert.match(msg, /^big\.png: /);
  assert.match(msg, /4 MB limit/);
});

test("formatBytes and displayName", () => {
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(2048), "2 KB");
  assert.equal(formatBytes(2.5 * MB), "2.5 MB");
  assert.equal(formatBytes(-1), "");
  assert.equal(displayName("dir/sub/x.png"), "x.png");
  assert.equal(displayName("a\u0000b\u001f.png"), "ab.png");
  assert.equal(displayName(""), "image");
  assert.ok(displayName(`${"x".repeat(100)}.png`).length <= 60);
});

// --- clipboard and drop --------------------------------------------------------

function fakeFile(name, type) {
  return { name, type, size: 10 };
}

test("filesFromTransfer takes every file item, ignores text items and duplicates", () => {
  const a = fakeFile("image.png", "image/png");
  const b = fakeFile("two.jpg", "image/jpeg");
  const pdf = fakeFile("x.pdf", "application/pdf");
  const data = {
    items: [
      { kind: "string", type: "text/plain", getAsFile: () => null },
      { kind: "file", type: "image/png", getAsFile: () => a },
      { kind: "file", type: "image/jpeg", getAsFile: () => b },
      // Not an image: kept, so precheckFile can refuse it with a message
      // instead of the drop doing nothing at all.
      { kind: "file", type: "application/pdf", getAsFile: () => pdf },
    ],
    // Browsers list the same files here too: they must not be added twice.
    files: [a, b, pdf],
  };
  assert.deepEqual(filesFromTransfer(data), [a, b, pdf]);
});

test("filesFromTransfer falls back to files (drops) and keeps every file for the byte check", () => {
  const heic = fakeFile("photo.heic", "");
  const png = fakeFile("p.png", "image/png");
  const txt = fakeFile("notes.txt", "text/plain");
  assert.deepEqual(filesFromTransfer({ items: [], files: [heic, png, txt] }), [heic, png, txt]);
  assert.deepEqual(filesFromTransfer(null), []);
  assert.deepEqual(filesFromTransfer({}), []);
});

test("a dropped non-image gets the picker's refusal from precheckFile", () => {
  const limits = readLimits({});
  const kind = sniffImageType(new TextEncoder().encode("%PDF-1.7 rest"));
  assert.equal(kind, null);
  const check = precheckFile({ name: "report.pdf", size: 1000, kind }, { count: 0, totalBytes: 0 }, limits);
  assert.equal(check.ok, false);
  assert.match(check.message, /report\.pdf: not a PNG, JPG, WEBP or HEIC image/);
});

test("transferHasText and dragHasFiles read the types list", () => {
  assert.equal(transferHasText({ types: ["Files"] }), false);
  assert.equal(transferHasText({ types: ["text/plain", "Files"] }), true);
  assert.equal(transferHasText({ types: ["text/html"] }), true);
  assert.equal(transferHasText(null), false);
  assert.equal(dragHasFiles({ types: ["Files"] }), true);
  assert.equal(dragHasFiles({ types: ["text/uri-list"] }), false);
  assert.equal(dragHasFiles(undefined), false);
});

// --- links and payloads -------------------------------------------------------

test("istDate converts epoch seconds to the IST calendar date", () => {
  // 2025-03-12 20:00 UTC is 2025-03-13 01:30 IST.
  assert.equal(istDate(Date.UTC(2025, 2, 12, 20, 0) / 1000), "2025-03-13");
  assert.equal(istDate(Date.UTC(2025, 2, 12, 3, 45) / 1000), "2025-03-12");
  assert.equal(istDate(0), "");
  assert.equal(istDate("x"), "");
});

test("linksFromContext pre-fills from the chart on screen", () => {
  const ctx = {
    symbol: "nifty",
    exchange: "nse_index",
    timeframe: "D",
    visible_range: { from: Date.UTC(2025, 0, 2, 4) / 1000, to: Date.UTC(2025, 2, 12, 4) / 1000 },
    chart: { huge: true },
  };
  assert.deepEqual(linksFromContext(ctx), {
    symbol: "NIFTY",
    exchange: "NSE_INDEX",
    timeframe: "D",
    range_from: "2025-01-02",
    range_to: "2025-03-12",
  });
  assert.deepEqual(linksFromContext(null), { symbol: "", exchange: "", timeframe: "", range_from: "", range_to: "" });
});

test("istDateToEpoch gives the first or last second of an IST day", () => {
  assert.equal(istDateToEpoch("2025-03-12"), Date.UTC(2025, 2, 11, 18, 30) / 1000);
  assert.equal(istDateToEpoch("2025-03-12", true), Date.UTC(2025, 2, 12, 18, 30) / 1000 - 1);
  assert.equal(istDate(istDateToEpoch("2025-03-12")), "2025-03-12");
  assert.equal(istDate(istDateToEpoch("2025-03-12", true)), "2025-03-12");
  assert.equal(istDateToEpoch("12/03/2025"), null);
  assert.equal(istDateToEpoch(""), null);
});

test("attachmentMeta trims, bounds, nulls empties and sends the range as epoch seconds", () => {
  assert.deepEqual(
    attachmentMeta({ caption: "  upper edge  ", symbol: "nifty", exchange: "nse", timeframe: "1h", range_from: "2025-03-12", range_to: "2025-01-02" }),
    {
      caption: "upper edge",
      symbol: "NIFTY",
      exchange: "NSE",
      timeframe: "1h",
      range_from: istDateToEpoch("2025-01-02"),
      range_to: istDateToEpoch("2025-03-12", true),
    },
  );
  // A one-day range is still from < to, as the server requires.
  const day = attachmentMeta({ range_from: "2025-03-12", range_to: "2025-03-12" });
  assert.ok(day.range_from < day.range_to);
  // Symbol and exchange go together: one alone clears both.
  const half = attachmentMeta({ symbol: "NIFTY", exchange: " " });
  assert.equal(half.symbol, null);
  assert.equal(half.exchange, null);
  assert.deepEqual(attachmentMeta({ caption: "", range_from: "12/03/2025" }), {
    caption: null,
    symbol: null,
    exchange: null,
    timeframe: null,
    range_from: null,
    range_to: null,
  });
  assert.equal(attachmentMeta({ caption: "x".repeat(900) }).caption.length, 500);
});

class FakeFormData {
  constructor() {
    this.entries = [];
  }
  append(key, value, name) {
    this.entries.push(name === undefined ? [key, value] : [key, value, name]);
  }
}

test("buildUploadForm sends the file as 'files' plus the set fields only", () => {
  const blob = { size: 3 };
  const form = buildUploadForm(blob, "chart.png", { caption: "zone", symbol: "nifty", exchange: "nse", range_from: "2025-03-12", range_to: "" }, FakeFormData);
  assert.deepEqual(form.entries, [
    ["files", blob, "chart.png"],
    ["caption", "zone"],
    ["symbol", "NIFTY"],
    ["exchange", "NSE"],
    ["range_from", String(istDateToEpoch("2025-03-12"))],
  ]);
});

test("readAttachment keeps only same-origin attachment URLs", () => {
  const ok = readAttachment({ id: "a1", url: "/attachments/a1/original", thumb_url: "/attachments/a1/thumb", width: 800, height: 600, bytes: 1234, deduplicated: true, caption: "c" });
  assert.deepEqual(ok, { id: "a1", url: "/attachments/a1/original", thumbUrl: "/attachments/a1/thumb", width: 800, height: 600, mime: "", bytes: 1234, deduplicated: true, sha256: "", caption: "c" });
  // The sha256 is kept (the tray spots the same image attached twice by it).
  const sha = "a".repeat(64);
  assert.equal(readAttachment({ id: "a3", sha256: sha }).sha256, sha);
  assert.equal(readAttachment({ id: "a3", sha256: "<script>" }).sha256, "");
  // A HEIC original is shown through the LLM copy (browsers cannot decode HEIC).
  assert.equal(readAttachment({ id: "a4", url: "/attachments/a4/llm" }).url, "/attachments/a4/llm");
  const evil = readAttachment({ id: "a/2", url: "https://evil.example/x.png", thumb_url: "javascript:alert(1)" });
  assert.equal(evil.url, "/attachments/a%2F2/original");
  assert.equal(evil.thumbUrl, "/attachments/a%2F2/thumb");
  assert.equal(readAttachment({ url: "/attachments/x/original" }), null);
  assert.equal(readAttachment(null), null);
});

test("readUploadResponse reads lists, wrapped lists and per-file errors", () => {
  const one = readUploadResponse([{ id: "a1" }]);
  assert.equal(one.items.length, 1);
  assert.deepEqual(one.errors, []);
  const wrapped = readUploadResponse({ attachments: [{ id: "a2" }], errors: [{ index: 1, name: "bad.gif", error: "not an image", error_type: "bad_type" }] });
  assert.equal(wrapped.items[0].id, "a2");
  assert.deepEqual(wrapped.errors, ["bad.gif: not an image"]);
  const inline = readUploadResponse([{ filename: "big.png", error: { message: "too large" } }]);
  assert.deepEqual(inline, { items: [], errors: ["big.png: too large"] });
  assert.deepEqual(readUploadResponse({ detail: "upload limit reached" }), { items: [], errors: ["upload limit reached"] });
  assert.deepEqual(readUploadResponse(null), { items: [], errors: [] });
});

test("buildMessageBody sends attachment ids in order, without duplicates", () => {
  const chart = { symbol: "NIFTY" };
  assert.deepEqual(buildMessageBody({ text: " hi ", chart, attachmentIds: ["b", "a", "b"] }), {
    text: "hi",
    chart,
    attachment_ids: ["b", "a"],
  });
  assert.deepEqual(buildMessageBody({ text: "hi", chart }), { text: "hi", chart });
  // Images only: a short stand-in text, since the route requires text.
  assert.equal(buildMessageBody({ text: "  ", chart, attachmentIds: ["a"] }).text, "");
  assert.equal(buildMessageBody({ text: "", chart }).text, "");
});

// --- stored messages ------------------------------------------------------------

test("readMessage keeps a user message's attachments and an answer's lessons", () => {
  const m = readMessage({ id: 1, role: "user", content: "x", attachments: [{ id: "a1" }], images_sent_to_model: false });
  assert.deepEqual(m.attachments, [{ id: "a1" }]);
  assert.equal(m.imagesSent, false);
  const a = readMessage({ id: 2, role: "assistant", content: "y", lessons: [{ lesson_id: "l1", title: "t" }] });
  assert.equal(a.lessons.length, 1);
  assert.equal(a.imagesSent, null);
  assert.deepEqual(readMessage({ role: "user" }).attachments, []);
});

// --- Teach mode -----------------------------------------------------------------

test("teach helpers build the request and read the stored mode", () => {
  assert.deepEqual(teachBody(true), { on: true });
  assert.deepEqual(teachBody("yes"), { on: false });
  assert.equal(teachUrl("a b/c"), "/api/chat/sessions/a%20b%2Fc/teach");
  assert.equal(readTeachMode({ teach_mode: true }), true);
  assert.equal(readTeachMode({ session: { teach_mode: false } }), false);
  assert.equal(readTeachMode({ on: true }), true);
  assert.equal(readTeachMode({ teach_mode: "1" }), null);
  assert.equal(readTeachMode(null), null);
  assert.ok(TEACH_PLACEHOLDER.length > 10);
});

// --- SSE events -----------------------------------------------------------------

test("readAttachmentsEvent and its status line", () => {
  assert.deepEqual(readAttachmentsEvent({ ids: ["a", "b", "a", 3, null], sent_to_model: true }), { ids: ["a", "b", "3"], sentToModel: true });
  assert.deepEqual(readAttachmentsEvent({}), { ids: [], sentToModel: null });
  assert.equal(attachmentsStatusText(1, true), "Image sent to the model.");
  assert.equal(attachmentsStatusText(2, false), "2 images saved with the message, not sent to the model.");
  assert.equal(attachmentsStatusText(3, null), "3 images attached.");
  assert.equal(attachmentsStatusText(0, true), "");
});

test("readLessonEvent reads created and updated lessons", () => {
  assert.deepEqual(readLessonEvent({ lesson_id: 7, title: " Zone  edges ", created: true }), { id: "7", title: "Zone edges", action: "created" });
  assert.equal(readLessonEvent({ lesson_id: "l1", title: "t", updated: true }).action, "updated");
  assert.equal(readLessonEvent({ lesson_id: "l1", action: "updated" }).action, "updated");
  assert.equal(readLessonEvent({ title: "no id" }), null);
  assert.equal(readLessonEvent(null), null);
  assert.equal(lessonText({ title: "", action: "created" }), "Lesson saved: Untitled lesson");
  assert.equal(lessonText({ title: "Edges", action: "updated" }), "Lesson updated: Edges");
  assert.equal(lessonUrl("a/b"), "/lessons/a%2Fb");
  assert.equal(lessonApiUrl("l1"), "/api/lessons/l1");
});

test("readNoVision accepts a slug or an object suggestion and guards the switch URL", () => {
  const phase5 = readNoVision({ code: "no_vision", text: "Blind model.", suggestion: "gpt-vision" });
  assert.deepEqual(phase5.suggestion, { slug: "gpt-vision", provider: "", label: "gpt-vision" });
  assert.equal(phase5.switchUrl, MODEL_OVERRIDE_URL);
  assert.deepEqual(phase5.attachmentIds, []);
  const phase6 = readNoVision({
    text: "t",
    attachment_ids: ["a1", "a2"],
    suggestion: { slug: "gpt-5.2", provider: "chatgpt_plan", display_name: "GPT 5.2" },
    switch_url: "/settings/models/override",
  });
  assert.deepEqual(phase6.suggestion, { slug: "gpt-5.2", provider: "chatgpt_plan", label: "GPT 5.2" });
  assert.deepEqual(phase6.attachmentIds, ["a1", "a2"]);
  assert.equal(readNoVision({ suggestion: "x", switch_url: "https://evil.example/switch" }).switchUrl, MODEL_OVERRIDE_URL);
  assert.equal(readNoVision({ suggestion: "x", switch_url: "//evil.example/switch" }).switchUrl, MODEL_OVERRIDE_URL);
  assert.equal(readNoVision({}).suggestion, null);
  assert.deepEqual(switchBody(phase6.suggestion), { role: "analyst", slug: "gpt-5.2", provider: "chatgpt_plan" });
  assert.deepEqual(switchBody(phase5.suggestion), { role: "analyst", slug: "gpt-vision" });
});

test("readNoVision reads the server's switch object (url and provider)", () => {
  const server = readNoVision({
    code: "no_vision",
    text: "Blind.",
    suggestion: "vision-1",
    attachment_ids: ["a1"],
    switch: { url: "/settings/models/override", method: "POST", body: { role: "analyst", provider: "openai_api", slug: "vision-1" } },
  });
  assert.equal(server.switchUrl, "/settings/models/override");
  assert.deepEqual(switchBody(server.suggestion), { role: "analyst", slug: "vision-1", provider: "openai_api" });
  assert.equal(readNoVision({ suggestion: "x", switch: { url: "https://evil.example/" } }).switchUrl, MODEL_OVERRIDE_URL);
});

// --- lightbox ---------------------------------------------------------------------

test("lightbox opens only same-origin attachment URLs and wraps steps", () => {
  assert.equal(isAllowedImageUrl("/attachments/abc-1/original"), true);
  assert.equal(isAllowedImageUrl("/attachments/abc/thumb"), true);
  assert.equal(isAllowedImageUrl("https://x.example/attachments/a/original"), false);
  assert.equal(isAllowedImageUrl("/attachments/../secret/original"), false);
  assert.equal(isAllowedImageUrl("data:image/png;base64,AAAA"), false);
  assert.equal(isAllowedImageUrl(""), false);
  assert.equal(stepIndex(0, -1, 3), 2);
  assert.equal(stepIndex(2, 1, 3), 0);
  assert.equal(stepIndex(1, 1, 3), 2);
  assert.equal(stepIndex(0, 1, 0), -1);
});

// --- estimated from image -----------------------------------------------------------

const ID = "6f1c1f6e-1111-4c2b-9e8e-000000000009";

function estimatedAnnotation(status = "proposed", source = "estimated_image") {
  const native = {
    id: ID,
    tool: "horizontal-line",
    points: [{ time: 3000, price: 22600 }],
    style: { color: "#000" },
    props: { copilot: { annotation_id: ID } },
    policy: { editable: true },
    visible: true,
  };
  const companion = {
    id: `${ID}:label`,
    tool: "text",
    points: [{ time: 3000, price: 22600 }],
    text: { value: "AI: Upper edge", color: "#000" },
  };
  return {
    id: ID,
    tool: "hline",
    status,
    points: [{ time: 3000, price: 22600, price_source: source }],
    native_themes: { light: { native, companions: [companion] }, dark: { native, companions: [companion] } },
  };
}

test("isEstimatedFromImage per point until accepted or confirmed", () => {
  assert.equal(isEstimatedFromImage(estimatedAnnotation()), true);
  assert.equal(isEstimatedFromImage(estimatedAnnotation("rejected")), true);
  assert.equal(isEstimatedFromImage(estimatedAnnotation("accepted")), false);
  assert.equal(isEstimatedFromImage(estimatedAnnotation("proposed", "snapped")), false);
  // An edit that moved the only point makes it "human": no label.
  assert.equal(isEstimatedFromImage(estimatedAnnotation("edited", "human")), false);
  // An edited zone whose other edge is still an image estimate keeps it.
  const zone = {
    status: "edited",
    points: [
      { time: 1, price: 22600, price_source: "human" },
      { time: 2, price: 22400, price_source: "estimated_image" },
    ],
  };
  assert.equal(isEstimatedFromImage(zone), true);
  assert.equal(isEstimatedFromImage(null), false);
});

test("annotationToNative labels image-estimated prices on the chart", () => {
  const drawings = annotationToNative(estimatedAnnotation(), { theme: "light", editable: true });
  const label = drawings.find((d) => d.id.endsWith(":label"));
  assert.equal(label.text.value, `AI: Upper edge (${ESTIMATED_IMAGE_TEXT})`);
  const confirmed = annotationToNative(estimatedAnnotation("proposed", "snapped"), { theme: "light", editable: true });
  assert.equal(confirmed.find((d) => d.id.endsWith(":label")).text.value, "AI: Upper edge");
  // The server's drawing set is never mutated.
  const ann = estimatedAnnotation();
  annotationToNative(ann, { theme: "light", editable: true });
  assert.equal(ann.native_themes.light.companions[0].text.value, "AI: Upper edge");
});
