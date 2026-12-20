"""A tiny, safe Markdown renderer for model text.

Model output is untrusted. Every line is HTML-escaped FIRST; only then are a
handful of patterns turned into tags this module writes itself: headings,
bullet and numbered lists, paragraphs, bold, italic, inline code and result
id citations. Links, images, raw HTML and attributes are never produced, so
nothing the model writes can become a script, a handler or a URL.
"""

from __future__ import annotations

import re
from html import escape
from typing import Final

from markupsafe import Markup

_HEADING: Final = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_BULLET: Final = re.compile(r"^\s{0,6}[-*+]\s+(.*)$")
_NUMBERED: Final = re.compile(r"^\s{0,6}\d+[.)]\s+(.*)$")
_CODE: Final = re.compile(r"`([^`\n]{1,200})`")
_BOLD: Final = re.compile(r"\*\*([^*\n]{1,500})\*\*")
_ITALIC: Final = re.compile(r"(?<![\w*])\*([^*\n]{1,500})\*(?![\w*])")
_CITE: Final = re.compile(r"\[(tr_\d{1,4}(?:\s*,\s*tr_\d{1,4})*)\]")
MAX_INPUT: Final = 100_000


def _inline(escaped: str) -> str:
    """Inline marks on an already escaped line. Code spans are protected first."""
    codes: list[str] = []

    def keep(match: re.Match[str]) -> str:
        codes.append(f"<code>{match.group(1)}</code>")
        return f"\x00{len(codes) - 1}\x00"

    text = _CODE.sub(keep, escaped)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    text = _CITE.sub(r'<span class="cite">[\1]</span>', text)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], text)


def render_markdown(text: str | None) -> Markup:
    """Safe HTML for ``text``."""
    source = (text or "")[:MAX_INPUT].replace("\r\n", "\n").replace("\x00", "")
    out: list[str] = []
    paragraph: list[str] = []
    list_tag: str | None = None

    def close_paragraph() -> None:
        if paragraph:
            out.append("<p>" + "<br>".join(paragraph) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for raw in source.split("\n"):
        line = escape(raw.rstrip(), quote=True)
        if not line.strip():
            close_paragraph()
            close_list()
            continue
        heading = _HEADING.match(line.strip())
        if heading:
            close_paragraph()
            close_list()
            level = min(6, len(heading.group(1)) + 2)  # h3 and below inside a message
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            continue
        bullet = _BULLET.match(line)
        numbered = None if bullet else _NUMBERED.match(line)
        if bullet or numbered:
            close_paragraph()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                close_list()
                out.append(f"<{tag}>")
                list_tag = tag
            item = (bullet or numbered).group(1)  # type: ignore[union-attr]
            out.append(f"<li>{_inline(item)}</li>")
            continue
        close_list()
        paragraph.append(_inline(line.strip()))
    close_paragraph()
    close_list()
    return Markup("".join(out))  # noqa: S704  (built only from escaped text and fixed tags)
