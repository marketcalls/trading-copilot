// Unit tests for the chat markdown subset: escaping first (XSS cases), the
// structured brief sections, confidence chips and tool result references.
// Run: node --test tests/js/

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ADVICE_NOTE,
  briefToMarkdown,
  confidenceOf,
  escapeHtml,
  inline,
  renderAnswer,
  renderMarkdown,
  sectionOf,
  splitBrief,
} from "../../app/static/js/chat/render.js";

// Every tag the renderer may emit; anything else in the output is a bug.
const ALLOWED_TAGS = new Set(["p", "br", "strong", "em", "code", "pre", "ul", "ol", "li", "h4", "section", "span"]);

function tagsIn(html) {
  return [...html.matchAll(/<\/?([a-zA-Z][a-zA-Z0-9]*)/g)].map((m) => m[1].toLowerCase());
}

function assertSafe(html) {
  // Escaped text never holds a raw "<", so every "<...>" here is real markup.
  const tags = html.match(/<[^>]*>/g) || [];
  for (const tag of tagsIn(html)) assert.ok(ALLOWED_TAGS.has(tag), `unexpected tag <${tag}> in ${html}`);
  for (const markup of tags) {
    for (const a of markup.matchAll(/\s([a-zA-Z-]+)=/g)) {
      assert.ok(["class", "data-ref", "title"].includes(a[1]), `unexpected attribute ${a[1]} in ${markup}`);
    }
  }
}

test("escapeHtml escapes the five HTML specials", () => {
  assert.equal(escapeHtml(`<a href="x" onclick='y'>&</a>`), "&lt;a href=&quot;x&quot; onclick=&#39;y&#39;&gt;&amp;&lt;/a&gt;");
  assert.equal(escapeHtml(null), "");
});

const XSS_CASES = [
  "<script>alert(1)</script>",
  '<img src=x onerror="alert(1)">',
  "<svg onload=alert(1)>",
  '"><script>alert(1)</script>',
  "**<b onmouseover=alert(1)>bold</b>**",
  "`<script>alert(1)</script>`",
  "```\n<script>alert(1)</script>\n```",
  "[click](javascript:alert(1))",
  "![x](javascript:alert(1))",
  "<a href=\"javascript:alert(1)\">x</a>",
  "- <iframe src=//evil></iframe>",
  "## <style>body{display:none}</style>",
  "tr_1\" onclick=\"alert(1)",
  "*<em onclick=alert(1)>*",
  "\u0000<script>alert(1)</script>",
  "\uE0000\uE001<script>",
  "<<script>script>alert(1)<</script>/script>",
];

for (const input of XSS_CASES) {
  // ASCII-only test names: pytest reads node's output in the console code page.
  const name = JSON.stringify(input).replace(/[^\x20-\x7e]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
  test(`no markup survives from model text: ${name.slice(0, 50)}`, () => {
    const md = renderMarkdown(input);
    assertSafe(md);
    assert.ok(!md.includes("<script"), md);
    assert.ok(!md.includes("<img"), md);
    assert.ok(!md.includes("<iframe"), md);
    assert.ok(!md.includes("<a "), md);
    const answer = renderAnswer(`## Facts\n${input}\n## Interpretation\n${input}`);
    assertSafe(answer);
    assert.ok(!answer.includes("<script"), answer);
  });
}

test("escaped text is shown, not dropped", () => {
  assert.equal(renderMarkdown("1 < 2 & 3 > 2"), "<p>1 &lt; 2 &amp; 3 &gt; 2</p>");
});

test("links stay text", () => {
  const html = renderMarkdown("[docs](https://example.com)");
  assert.ok(!html.includes("<a"), html);
  assert.ok(html.includes("https://example.com"), html);
});

test("the subset: bold, italic, code, lists, headings, code fences, line breaks", () => {
  assert.equal(inline("**up** and *down* and `atr(14)`"), "<strong>up</strong> and <em>down</em> and <code>atr(14)</code>");
  assert.equal(renderMarkdown("- a\n- b"), "<ul><li>a</li><li>b</li></ul>");
  assert.equal(renderMarkdown("1. a\n2. b"), "<ol><li>a</li><li>b</li></ol>");
  assert.equal(renderMarkdown("### Title"), "<h4>Title</h4>");
  assert.equal(renderMarkdown("line one\nline two"), "<p>line one<br>line two</p>");
  assert.equal(renderMarkdown("```\n**not bold**\n```"), "<pre><code>**not bold**</code></pre>");
  // Bold markers inside inline code stay literal.
  assert.equal(inline("`**x**`"), "<code>**x**</code>");
  // Snake case is not italic.
  assert.equal(inline("pivot_strength_value"), "pivot_strength_value");
});

test("an unterminated fence while streaming renders as code so far", () => {
  assert.equal(renderMarkdown("```\npartial <b>"), "<pre><code>partial &lt;b&gt;</code></pre>");
});

test("tool result ids become reference chips, not inside code", () => {
  const html = inline("Close is above the zone (tr_3, tr_12).");
  assert.ok(html.includes('<span class="chat-ref" data-ref="tr_3" title="Tool result tr_3">tr_3</span>'), html);
  assert.ok(html.includes('data-ref="tr_12"'), html);
  assert.equal(inline("`tr_3`"), "<code>tr_3</code>");
  assert.equal(inline("xtr_3"), "xtr_3");
});

const BRIEF = [
  "Here is the read.",
  "",
  "## Facts",
  "- Daily closes made HH and HL (tr_1).",
  "- ATR(14) is 42.5 (tr_2).",
  "",
  "## Interpretation",
  "Uptrend intact on D and W.",
  "Confidence: **High**",
  "",
  "**Drawings proposed:** 2 swing labels and one demand zone.",
  "",
  "## Applied",
  "",
  "## Note",
  "Not financial advice.",
].join("\n");

test("splitBrief finds the brief sections and the preamble", () => {
  const brief = splitBrief(BRIEF);
  assert.ok(brief);
  assert.equal(brief.preamble, "Here is the read.");
  assert.deepEqual(brief.sections.map((s) => s.key), ["facts", "interpretation", "drawings", "applied", "note"]);
  assert.equal(brief.sections[2].body, "2 swing labels and one demand zone.");
  assert.equal(brief.sections[3].body, "");
  assert.equal(splitBrief("Just a sentence."), null);
});

test("section headings in the common forms", () => {
  assert.equal(sectionOf("## Facts").section.key, "facts");
  assert.equal(sectionOf("**Interpretation**").section.key, "interpretation");
  assert.equal(sectionOf("Drawings proposed:").section.key, "drawings");
  assert.equal(sectionOf("### Applied memories, best practices and skills").section.key, "applied");
  assert.equal(sectionOf("Not financial advice").section.key, "note");
  assert.equal(sectionOf("Facts show a higher high."), null);
  assert.equal(sectionOf("## Summary"), null);
});

test("a heading inside a code fence is not a section", () => {
  assert.equal(splitBrief("```\n## Facts\n```"), null);
});

test("renderAnswer wraps sections, adds the confidence chip and an empty marker", () => {
  const html = renderAnswer(BRIEF);
  assertSafe(html);
  assert.ok(html.startsWith("<p>Here is the read.</p>"), html);
  assert.ok(html.includes('<section class="chat-brief chat-brief-facts"><h4 class="chat-brief-title">Facts</h4>'), html);
  assert.ok(html.includes('<span class="chat-confidence chat-confidence-high">Confidence: high</span>'), html);
  assert.ok(html.includes('<section class="chat-brief chat-brief-applied"><h4 class="chat-brief-title">Applied</h4><p class="chat-brief-empty">None.</p></section>'), html);
  assert.ok(html.includes("chat-brief-drawings"), html);
  assert.ok(html.includes("chat-brief-note"), html);
});

test("confidence levels normalise to high, medium, low", () => {
  assert.equal(confidenceOf("Confidence: Very High"), "high");
  assert.equal(confidenceOf("confidence level - moderate"), "medium");
  assert.equal(confidenceOf("**Confidence:** low"), "low");
  assert.equal(confidenceOf("I am confident"), null);
});

test("briefToMarkdown renders stored parts, keeping the empty Applied list", () => {
  const md = briefToMarkdown({
    facts: [{ text: "HH at 2950", result_ids: ["tr_1"] }, "ATR 42"],
    interpretation: { text: "Uptrend", confidence: "medium" },
    drawings: [],
    applied: [],
    disclaimer: "Not financial advice.",
  });
  const brief = splitBrief(md);
  assert.deepEqual(brief.sections.map((s) => s.key), ["facts", "interpretation", "drawings", "applied", "note"]);
  assert.ok(md.includes("- HH at 2950 (tr_1)"), md);
  assert.equal(confidenceOf(brief.sections[1].body), "medium");
  assert.equal(briefToMarkdown(null), "");
  const html = renderAnswer(briefToMarkdown({ facts: ["<script>x</script>"] }));
  assertSafe(html);
});

test("the advice note is plain text with no dashes", () => {
  assert.ok(ADVICE_NOTE.startsWith("Not financial advice."));
  assert.ok(!/[\u2013\u2014]/.test(ADVICE_NOTE));
});

test("prose lines that start with a section word stay prose", () => {
  const text = "The zone held on the daily.\nNote that volume was light\nApplied pressure from sellers";
  assert.equal(splitBrief(text), null);
  const html = renderAnswer(text);
  assert.ok(html.includes("Note that volume was light"), html);
  assert.ok(html.includes("Applied pressure from sellers"), html);
  assert.ok(!html.includes("chat-brief"), html);
  assert.equal(sectionOf("Facts show a higher high"), null);
  assert.equal(sectionOf("Interpretation of the move is hard"), null);
  // Exact titles, marked up or bare, still open sections.
  assert.equal(sectionOf("Facts").section.key, "facts");
  assert.equal(sectionOf("note:").section.key, "note");
  assert.equal(sectionOf("**Note**").section.key, "note");
  assert.equal(sectionOf("## Drawings").section.key, "drawings");
});

test("confidence uses the server's vocabulary and the server's value wins", () => {
  // Line anchored, like app/agents/brief.py: mid-sentence is not a level.
  assert.equal(confidenceOf("Uptrend. Confidence: high"), null);
  assert.equal(confidenceOf("Uptrend.\nConfidence level: very low"), "low");
  const brief = "## Facts\n- a (tr_1)\n## Interpretation\nUp.\nConfidence: moderate";
  assert.ok(renderAnswer(brief).includes("chat-confidence-medium"));
  // The done event (or the stored brief) carries the parsed value.
  assert.ok(renderAnswer(brief, { confidence: "high" }).includes("chat-confidence-high"));
  assert.ok(!renderAnswer(brief, { confidence: null }).includes("chat-confidence"));
});

test("reflectionAnswer matches the stored reflection answer", async () => {
  const { reflectionAnswer } = await import("../../app/static/js/chat/render.js");
  const text = reflectionAnswer("Filed two.", [
    { id: "a", kind: "memory", title: "Uses  20/50 EMA" },
    { id: "b", kind: "skill_draft", title: "Weekly routine" },
  ]);
  assert.equal(
    text,
    "Filed two.\n\n**Proposals waiting for your approval** (open the Learning page to review):\n" +
      "- Memory: Uses 20/50 EMA\n- Skill draft: Weekly routine",
  );
  assert.equal(reflectionAnswer("", []), "The reflection filed no proposals.");
  assert.equal(reflectionAnswer("Nothing new.", null), "Nothing new.");
});
