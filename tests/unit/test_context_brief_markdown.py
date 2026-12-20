"""The structured brief parser and the safe Markdown renderer for model text."""

from __future__ import annotations

import re

import pytest

from app.agents.brief import cited_ids, parse_brief
from app.agents.markdown import render_markdown

BRIEF = """## Facts
- Last close 1033.40 [tr_1].
- Three touches of the zone top [tr_2, tr_3].
- A number with no source.
## Interpretation
Buyers defend the range low.
**Confidence:** High
## Drawings proposed
- Support at 990.25.
## Applied
- None
## Note
Not financial advice.
"""


def test_brief_facts_keep_citations_and_verification() -> None:
    brief = parse_brief(BRIEF, known_ids={"tr_1", "tr_2"})
    assert brief.structured
    assert [f["result_ids"] for f in brief.facts] == [["tr_1"], ["tr_2", "tr_3"], []]
    assert [f["verified"] for f in brief.facts] == [True, False, False]
    assert brief.interpretation == "Buyers defend the range low."
    assert brief.confidence == "high"
    assert brief.applied == []


def test_bold_headings_are_sections_too() -> None:
    text = "**Facts**\n- Close 10 [tr_1]\n**Interpretation:**\nFlat.\nConfidence: low\n"
    brief = parse_brief(text, {"tr_1"})
    assert brief.facts[0]["verified"] and brief.confidence == "low"


def test_plain_reply_is_not_a_brief() -> None:
    brief = parse_brief("Which timeframe do you mean, D or 1h?", set())
    assert not brief.structured and brief.facts == [] and brief.confidence is None


def test_cited_ids_are_unique_in_order() -> None:
    assert cited_ids("[tr_2] then tr_1 and tr_2 again, not xtr_3") == ["tr_2", "tr_1"]


@pytest.mark.parametrize(
    "attack",
    [
        "<script>alert(1)</script>",
        '<img src=x onerror="alert(1)">',
        "[click](javascript:alert(1))",
        "**<b onmouseover=alert(1)>x</b>**",
        "`<script>`",
        "# <iframe src=//evil>",
    ],
)
def test_markdown_escapes_everything(attack: str) -> None:
    html = str(render_markdown(attack))
    # Only the renderer's own attribute-free tags may remain as markup.
    stripped = re.sub(r"</?(p|h3|h4|ul|ol|li|strong|em|code)>", "", html)
    stripped = stripped.replace('<span class="cite">', "").replace("</span>", "")
    assert "<" not in stripped and ">" not in stripped
    assert "href" not in html


def test_markdown_subset() -> None:
    html = str(render_markdown("## Facts\n- **Close** 10 [tr_1]\n- `code` and *note*\n\nText"))
    assert "<h3>Facts</h3>" in html or "<h4>Facts</h4>" in html
    assert "<ul>" in html and "<li><strong>Close</strong> 10" in html
    assert '<span class="cite">[tr_1]</span>' in html
    assert "<code>code</code>" in html and "<em>note</em>" in html
    assert "<p>Text</p>" in html


def test_markdown_handles_empty_and_numbered() -> None:
    assert str(render_markdown(None)) == ""
    html = str(render_markdown("1. one\n2. two"))
    assert "<ol>" in html and html.count("<li>") == 2
