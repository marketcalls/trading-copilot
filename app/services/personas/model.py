"""Validation of a persona: choices, limits and text cleaning.

Every free-text field is cleaned before it is stored, because persona text
is later shown to the model (inside a fenced data section, see render.py):

* control characters are dropped and whitespace is collapsed, so a field is
  always one line and cannot start a new Markdown block;
* backticks become apostrophes, so the text can never close the fence;
* leading Markdown markers (``#``, ``>``, list bullets) are stripped, so a
  rule cannot pose as a heading of the instructions;
* every field and list has a hard size limit.

Lists (focus markets and styles, always and never rules) accept a JSON list
or a newline-separated text (the page's textareas), are de-duplicated case
insensitively and keep their order.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.models.persona import (
    PERSONA_OUTPUT_FORMATS,
    PERSONA_RISK_STANCES,
    PERSONA_TONES,
    PERSONA_VERBOSITY,
)

MAX_NAME: Final = 60
MAX_ROLE: Final = 200
MAX_FOCUS_ITEMS: Final = 8
MAX_FOCUS_CHARS: Final = 40
MAX_RULES: Final = 10
MAX_RULE_CHARS: Final = 200

Tone = Literal["neutral", "direct", "friendly", "teaching"]
Verbosity = Literal["concise", "balanced", "detailed"]
RiskStance = Literal["conservative", "balanced", "opportunistic"]
OutputFormat = Literal["structured_brief", "checklist_brief", "scenario_brief"]

# Labels for the page; the keys are the stored values (frozen in migration 0011).
TONE_LABELS: Final[dict[str, str]] = {
    "neutral": "Neutral",
    "direct": "Direct",
    "friendly": "Friendly",
    "teaching": "Teaching",
}
VERBOSITY_LABELS: Final[dict[str, str]] = {
    "concise": "Concise (about 80 to 150 words)",
    "balanced": "Balanced (about 150 to 300 words)",
    "detailed": "Detailed (about 300 to 500 words)",
}
RISK_LABELS: Final[dict[str, str]] = {
    "conservative": "Conservative",
    "balanced": "Balanced",
    "opportunistic": "Opportunistic",
}
FORMAT_LABELS: Final[dict[str, str]] = {
    "structured_brief": "Structured brief (default)",
    "checklist_brief": "Structured brief with a checklist",
    "scenario_brief": "Structured brief with scenarios",
}
MARKET_SUGGESTIONS: Final[tuple[str, ...]] = (
    "Equities",
    "Indices",
    "F&O",
    "Commodities",
    "Currency",
    "Crypto",
)
STYLE_SUGGESTIONS: Final[tuple[str, ...]] = (
    "Intraday",
    "Swing",
    "Positional",
    "Investing",
    "Options",
)

# The label tables must name exactly the stored choices.
for _labels, _choices in (
    (TONE_LABELS, PERSONA_TONES),
    (VERBOSITY_LABELS, PERSONA_VERBOSITY),
    (RISK_LABELS, PERSONA_RISK_STANCES),
    (FORMAT_LABELS, PERSONA_OUTPUT_FORMATS),
):
    if tuple(_labels) != _choices:  # pragma: no cover - a coding error
        raise RuntimeError("persona labels and stored choices differ")

_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ()&/+.,'_-]*$")
_FOCUS_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &/+.()_-]*$")
_LEADING_MARKS: Final = re.compile(r"^(?:[#>*+\-]+|\d+[.)])\s*")


def clean_line(value: Any) -> str:
    """One line of plain text: no control characters, no backticks, no leading markup."""
    text = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in str(value if value is not None else "")
    )
    text = " ".join(text.replace("`", "'").split())
    # Strip leading Markdown markers until none is left ("## - rule").
    previous = None
    while previous != text:
        previous = text
        text = _LEADING_MARKS.sub("", text).strip()
    return text


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return value.splitlines()
    if isinstance(value, list | tuple):
        return [str(v) for v in value if v is not None]
    raise ValueError("must be a list of strings or one item per line")


def clean_list(value: Any, *, max_items: int, max_chars: int, what: str) -> list[str]:
    """Cleaned, de-duplicated items; raises ValueError past a limit."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _as_list(value):
        item = clean_line(raw)
        if not item:
            continue
        if len(item) > max_chars:
            raise ValueError(f"each {what} must be at most {max_chars} characters")
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    if len(out) > max_items:
        raise ValueError(f"at most {max_items} {what}s")
    return out


class PersonaIn(BaseModel):
    """A persona as the API and the page submit it (validated and cleaned)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=MAX_NAME)
    role: str = Field(default="", max_length=MAX_ROLE)
    tone: Tone = "neutral"
    verbosity: Verbosity = "balanced"
    risk_stance: RiskStance = "balanced"
    markets: list[str] = Field(default_factory=list)
    styles: list[str] = Field(default_factory=list)
    always_rules: list[str] = Field(default_factory=list)
    never_rules: list[str] = Field(default_factory=list)
    output_format: OutputFormat = "structured_brief"

    @model_validator(mode="before")
    @classmethod
    def _focus_object(cls, data: Any) -> Any:
        # The JSON API may send focus as {"markets": [...], "styles": [...]}.
        if isinstance(data, dict) and "focus" in data:
            data = dict(data)
            focus = data.pop("focus")
            if focus is not None and not isinstance(focus, dict):
                raise ValueError("focus must be an object with markets and styles")
            focus = focus or {}
            unknown = set(focus) - {"markets", "styles"}
            if unknown:
                raise ValueError("focus may only have markets and styles")
            data.setdefault("markets", focus.get("markets"))
            data.setdefault("styles", focus.get("styles"))
        return data

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, value: Any) -> str:
        text = clean_line(value)
        if text and not _NAME_RE.match(text):
            raise ValueError("use letters, digits, spaces and ( ) & / + . , ' _ - only")
        return text

    @field_validator("role", mode="before")
    @classmethod
    def _role(cls, value: Any) -> str:
        return clean_line(value)

    @field_validator("markets", "styles", mode="before")
    @classmethod
    def _focus(cls, value: Any) -> list[str]:
        items = clean_list(
            value, max_items=MAX_FOCUS_ITEMS, max_chars=MAX_FOCUS_CHARS, what="focus item"
        )
        for item in items:
            if not _FOCUS_RE.match(item):
                raise ValueError("focus items use letters, digits, spaces and & / + . ( ) _ -")
        return items

    @field_validator("always_rules", "never_rules", mode="before")
    @classmethod
    def _rules(cls, value: Any) -> list[str]:
        return clean_list(value, max_items=MAX_RULES, max_chars=MAX_RULE_CHARS, what="rule")

    @property
    def focus(self) -> dict[str, list[str]]:
        return {"markets": list(self.markets), "styles": list(self.styles)}


def error_messages(exc: Exception) -> dict[str, str]:
    """Pydantic errors as {field: message} for the page and the API (no input echoed)."""
    from pydantic import ValidationError

    if not isinstance(exc, ValidationError):
        return {"form": str(exc)}
    out: dict[str, str] = {}
    for error in exc.errors(include_url=False, include_input=False):
        loc = [str(p) for p in error.get("loc", ())]
        key = loc[0] if loc else "form"
        message = str(error.get("msg", "invalid"))
        out.setdefault(key, message.removeprefix("Value error, "))
    return out
