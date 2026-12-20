"""The skill spec: what a skill version is made of, validated before anything is stored.

A spec arrives from the Skill-builder agent's tool call, from an imported
SKILL.md or from a Phase 7 skill_draft proposal, so nothing in it is
trusted:

``name``
    Agno's SKILL.md rule (agno/skills/validator.py): at most 64 characters,
    lower-case letters, digits and single hyphens, no hyphen at either end.
    It is also the export directory name, so it never changes. Checked here
    and again with Agno's own ``validate_metadata`` so the two never drift.
``description``
    At most 1024 characters (Agno's limit).
``triggers``
    Where the skill applies: ``symbols``, ``exchanges``, ``timeframes`` and
    ``task_tags`` (normalised exactly like a Phase 7 scope, one vocabulary)
    plus ``phrases`` the user may say ("weekly balance").
``steps``
    The step-by-step instructions, one text per step.
``tool_params``
    The analysis parameters the skill uses: ``analysis_prefs`` field names
    and values, checked by the same pydantic model (and its bounds) that
    guards the Settings form, and each one must be read by one of the
    analysis tools the skill uses (their ``overrides`` parameter). Friendly
    names are accepted and stored under the field name: ``pivot_strength``
    (both pivot sides), ``touches``, ``bars``, ``timeframes`` (the top-down
    stack) and ``indicators`` (preferred indicators with their params).
``allowed_tools``
    Analyst tool names the steps use (Agno ``allowed-tools``); each must be
    on the Analyst's allow-list. Skill tools that read or run scripts are
    refused by name: skills never execute code.
``examples``
    Lessons, lesson images and chart snapshots that illustrate the skill.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable, Mapping
from functools import cache
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.services.analysis.prefs import AnalysisPrefs
from app.services.learning import scope as scope_mod
from app.services.lessons.text import clean_text

NAME_LIMIT: Final = 64
TITLE_LIMIT: Final = 200
DESCRIPTION_LIMIT: Final = 1024
STEP_LIMIT: Final = 500
MAX_STEPS: Final = 20
PHRASE_LIMIT: Final = 80
MAX_PHRASES: Final = 12
MAX_TOOL_PARAMS: Final = 24
MAX_ALLOWED_TOOLS: Final = 16
MAX_EXAMPLES: Final = 12
CAPTION_LIMIT: Final = 300
CHANGE_SUMMARY_LIMIT: Final = 1000

_NAME: Final = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_REF_ID: Final = re.compile(r"^[A-Za-z0-9-]{1,36}$")
# Indicator parameters inside a skill: short identifiers and short tokens
# only. They are written into SKILL.md (frontmatter and body) and returned
# by get_skill_instructions, so free text here would bypass the step limits
# and could break the frontmatter.
_INDICATOR_PARAM_KEY: Final = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_INDICATOR_PARAM_TOKEN: Final = re.compile(r"^[A-Za-z0-9_.]{1,32}$")

# Tools no skill may name: Agno's script tool can start a subprocess, and
# skills never execute code (docs/phase0-research.md b4).
FORBIDDEN_SKILL_TOOLS: Final[frozenset[str]] = frozenset({"get_skill_script"})

# Friendly names a model or a person uses, mapped to analysis_prefs fields.
PARAM_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "pivot_strength": ("pivot_left", "pivot_right"),
    "balance_touches": ("balance_min_touches",),
    "touches": ("balance_min_touches",),
    "min_touches": ("balance_min_touches",),
    "balance_tolerance_atr": ("balance_touch_tolerance_atr",),
    "balance_tolerance_pct": ("balance_touch_tolerance_pct",),
    "tolerance_atr": ("balance_touch_tolerance_atr",),
    "min_bars": ("balance_min_bars",),
    "bars": ("analysis_bars",),
    "timeframes": ("topdown_stack",),
    "stack": ("topdown_stack",),
    "indicators": ("preferred_indicators",),
}

# Fields read by no particular analysis tool but by the window of all of them.
_WINDOW_FIELDS: Final = ("analysis_bars", "max_swings_reported")


class SkillSpecError(ValueError):
    """A skill spec that cannot be stored; the message says why (no input values echoed)."""


def check_name(value: Any) -> str:
    """The skill name if it follows Agno's SKILL.md rule; raises SkillSpecError."""
    name = str(value or "").strip()
    if not name:
        raise SkillSpecError("a skill name is required")
    if len(name) > NAME_LIMIT:
        raise SkillSpecError(f"a skill name has at most {NAME_LIMIT} characters")
    if not _NAME.match(name):
        raise SkillSpecError(
            "a skill name is lower-case letters, digits and single hyphens, "
            "with no hyphen at the start or end"
        )
    return name


def slugify(text: Any, limit: int = NAME_LIMIT) -> str:
    """A valid skill name derived from a title ("Weekly balance zones" -> weekly-balance-zones)."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:limit].strip("-")
    return slug or "skill"


def agno_metadata_errors(name: str, description: str) -> list[str]:
    """Agno's own validator on the frontmatter fields we write (parity check)."""
    from agno.skills.validator import validate_metadata

    return validate_metadata({"name": name, "description": description})


_DASH_RUN: Final = re.compile(r"-{3,}")


def clean_block(value: Any, limit: int) -> str:
    """Cleaned text with runs of three or more hyphens shortened to two.

    Agno splits SKILL.md on the first two ``---``, so such a run inside a
    description or a step would cut the exported frontmatter short.
    """
    return _DASH_RUN.sub("--", clean_text(value, limit)) if isinstance(value, str) else ""


def _clean_line(value: Any, limit: int) -> str:
    return clean_block(value, limit).replace("\n", " ").strip()


def _string_list(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, Mapping):
        return list(value)
    raise SkillSpecError("expected a list of texts")


def _refuse_dash_runs(data: Mapping[str, Any]) -> None:
    """Refuse scope values with a run of three hyphens (symbols allow hyphens).

    Agno splits SKILL.md on ``---``; a symbol such as ``NIFTY---X`` would
    cut the exported frontmatter and re-import as a different, broader
    skill. Refusing is safer than dropping the value, which would also
    widen the skill without saying so.
    """
    for key, value in data.items():
        values = value if isinstance(value, list | tuple) else [value]
        for item in values:
            if isinstance(item, str) and _DASH_RUN.search(item):
                raise ValueError(f"trigger {key} values cannot contain '---'")


class SkillTriggers(BaseModel):
    """When a skill applies. Empty lists match anything."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbols: list[str] = Field(default_factory=list)
    exchanges: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    task_tags: list[str] = Field(default_factory=list)
    phrases: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, raw: Any) -> Any:
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise ValueError("triggers must be an object")
        data = dict(raw)
        phrases = data.pop("phrases", None)
        if "phrase" in data:
            phrases = _string_list(phrases) + _string_list(data.pop("phrase"))
        _refuse_dash_runs(data)
        try:
            scope = scope_mod.normalise_scope(data)
        except scope_mod.ScopeError as exc:
            raise ValueError(str(exc)) from None
        return {**scope, "phrases": _phrases(phrases)}

    def scope(self) -> dict[str, list[str]]:
        """The four scope lists, for scope.match_score."""
        return {key: list(getattr(self, key)) for key in scope_mod.SCOPE_KEYS}

    @property
    def is_global(self) -> bool:
        return scope_mod.is_global(self.scope()) and not self.phrases


def _phrases(raw: Any) -> list[str]:
    out: list[str] = []
    for item in _string_list(raw):
        text = _clean_line(item, PHRASE_LIMIT).lower() if isinstance(item, str) else ""
        if len(text) < 2:
            continue
        if text not in out:
            out.append(text)
    if len(out) > MAX_PHRASES:
        raise ValueError(f"at most {MAX_PHRASES} trigger phrases")
    return out


class SkillExampleSpec(BaseModel):
    """One example: a lesson, a lesson image (attachment) or a lesson's chart snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["lesson", "attachment", "chart_snapshot"]
    ref_id: str
    caption: str | None = None

    @field_validator("ref_id")
    @classmethod
    def _ref(cls, value: str) -> str:
        value = str(value).strip()
        if not _REF_ID.match(value):
            raise ValueError("an example reference is a lesson or attachment id")
        return value

    @field_validator("caption")
    @classmethod
    def _caption(cls, value: str | None) -> str | None:
        return _clean_line(value, CAPTION_LIMIT) or None


@cache
def param_tools() -> dict[str, frozenset[str]]:
    """Analysis tool name -> the analysis_prefs fields it reads.

    Only tools whose signature takes ``overrides`` can receive a skill's
    parameters, so the map is checked against the real tool functions: a
    tool that loses that parameter drops out and its fields become invalid
    instead of silently doing nothing.
    """
    from app.agents.tools import analysis
    from app.services.analysis import service

    fields: dict[str, tuple[str, ...]] = {
        "detect_swings": (*service.SWING_PARAMS, *_WINDOW_FIELDS),
        "classify_trend": (*service.TREND_PARAMS, *_WINDOW_FIELDS),
        "detect_balance_zones": (*service.BALANCE_PARAMS, "analysis_bars"),
        "top_down_summary": (*service.TOPDOWN_PARAMS, "topdown_stack"),
    }
    out: dict[str, frozenset[str]] = {}
    for tool in analysis.TOOLS:
        if tool.__name__ in fields and "overrides" in inspect.signature(tool).parameters:
            out[tool.__name__] = frozenset(fields[tool.__name__])
    # Preferred indicators are read by the context and the indicator tools
    # (the model computes them with compute_indicator), not via overrides.
    out["compute_indicator"] = frozenset({"preferred_indicators"})
    return out


def fields_for_tool(tool_name: str) -> frozenset[str]:
    return param_tools().get(tool_name, frozenset())


def _analyst_tools() -> frozenset[str]:
    from app.agents import safety

    return safety.ALLOWED_TOOLS


def clean_allowed_tools(raw: Any) -> list[str]:
    """Analyst tool names, each on the allow-list; script tools are refused by name."""
    from app.agents import safety

    out: list[str] = []
    for item in _string_list(raw):
        name = str(item).strip()
        if not name:
            continue
        if name in FORBIDDEN_SKILL_TOOLS:
            raise SkillSpecError(f"a skill cannot use {name}: skills never run scripts")
        if name not in _analyst_tools() or safety.looks_like_trading(name):
            raise SkillSpecError(f"unknown tool {name[:64]!r}: use the Analyst's tool names")
        if name not in out:
            out.append(name)
    if len(out) > MAX_ALLOWED_TOOLS:
        raise SkillSpecError(f"at most {MAX_ALLOWED_TOOLS} tools")
    return out


def _expand_params(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in raw.items():
        key = str(name).strip()
        for target in PARAM_ALIASES.get(key, (key,)):
            if target in out and out[target] != value:
                raise SkillSpecError(f"tool parameter {target} is given twice")
            out[target] = value
    return out


@cache
def indicator_names() -> frozenset[str]:
    """The indicator catalogue's names (from its metadata file; no SDK self-test)."""
    from app.services.indicator_catalog import load_meta

    return frozenset(str(name) for name in (load_meta().get("indicators") or {}))


def _indicator_value(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int | float):
        return value == value and value not in (float("inf"), float("-inf"))
    return isinstance(value, str) and bool(_INDICATOR_PARAM_TOKEN.match(value))


def _check_indicators(raw: Any) -> None:
    """Strict checks of a skill's preferred indicators; raises SkillSpecError.

    AnalysisPrefs accepts any string as an indicator parameter (the Settings
    form is the user's own input). A skill's values come from a model or an
    imported file and end up in SKILL.md, so here keys are identifiers,
    strings are short tokens (``close``, ``SMA``, ``Session``) and every name
    is a catalogue indicator.
    """
    if not isinstance(raw, list):
        return  # AnalysisPrefs reports the type error.
    names = indicator_names()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        if name not in names:
            raise SkillSpecError(
                f"unknown indicator {name[:40]!r} in preferred_indicators; use catalogue names "
                "such as ema or rsi"
            )
        params = item.get("params") or {}
        if not isinstance(params, Mapping):
            continue
        for key, value in params.items():
            if not isinstance(key, str) or not _INDICATOR_PARAM_KEY.match(key):
                raise SkillSpecError(
                    "indicator parameter names are lower-case identifiers (at most 32 characters)"
                )
            if not _indicator_value(value):
                raise SkillSpecError(
                    f"indicator parameter {key} must be a number, true or false, or a short "
                    "token of letters, digits, '_' and '.' (at most 32 characters)"
                )


def _explain(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_url=False, include_input=False)[:3]:
        message = str(error.get("msg", "invalid")).removeprefix("Value error, ")
        where = ".".join(str(p) for p in error.get("loc", ()))
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts) or "invalid skill"


def clean_tool_params(raw: Any, allowed_tools: Iterable[str] = ()) -> dict[str, Any]:
    """The skill's analysis parameters, validated; raises SkillSpecError.

    Values are checked over the defaults with AnalysisPrefs (bounds, stack
    codes, indicator names and params); every field must be read by one of
    ``allowed_tools`` (or by any analysis tool when none is named), so a
    parameter that no tool of the skill would use is refused.
    """
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SkillSpecError("tool parameters must be an object of name: value")
    expanded = _expand_params(raw)
    if len(expanded) > MAX_TOOL_PARAMS:
        raise SkillSpecError(f"at most {MAX_TOOL_PARAMS} tool parameters")
    unknown = sorted(k for k in expanded if k not in AnalysisPrefs.model_fields)
    if unknown:
        shown = ", ".join(u[:40] for u in unknown[:5])
        raise SkillSpecError(
            f"unknown tool parameter: {shown}; use analysis preference names such as "
            "pivot_left, balance_min_bars, balance_min_touches or topdown_stack"
        )
    if "preferred_indicators" in expanded:
        _check_indicators(expanded["preferred_indicators"])
    try:
        checked = AnalysisPrefs.model_validate({**AnalysisPrefs().model_dump(), **expanded})
    except ValidationError as exc:
        raise SkillSpecError(f"invalid tool parameter: {_explain(exc)}") from None
    tools = list(allowed_tools)
    readers = param_tools()
    relevant = [readers[t] for t in tools if t in readers] if tools else list(readers.values())
    read = frozenset().union(*relevant) if relevant else frozenset()
    unused = sorted(k for k in expanded if k not in read)
    if unused:
        named = ", ".join(tools) if tools else "the analysis tools"
        raise SkillSpecError(
            f"tool parameter {', '.join(unused[:5])} is not read by {named}; "
            "add the tool that uses it or drop the parameter"
        )
    dumped = checked.model_dump(mode="json")
    return {key: dumped[key] for key in sorted(expanded)}


class SkillSpec(BaseModel):
    """A complete, validated skill version (what service.py stores)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    title: str
    description: str
    triggers: SkillTriggers = Field(default_factory=SkillTriggers)
    steps: list[str]
    tool_params: dict[str, Any] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)
    examples: list[SkillExampleSpec] = Field(default_factory=list)

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, value: Any) -> str:
        try:
            return check_name(value)
        except SkillSpecError as exc:
            raise ValueError(str(exc)) from None

    @field_validator("title", mode="before")
    @classmethod
    def _title(cls, value: Any) -> str:
        text = _clean_line(value, TITLE_LIMIT)
        if not text:
            raise ValueError("a title is required")
        return text

    @field_validator("description", mode="before")
    @classmethod
    def _description(cls, value: Any) -> str:
        if isinstance(value, str) and len(value.strip()) > DESCRIPTION_LIMIT:
            raise ValueError(f"the description has at most {DESCRIPTION_LIMIT} characters")
        text = clean_block(value, DESCRIPTION_LIMIT)
        if not text:
            raise ValueError("a description is required")
        return text

    @field_validator("steps", mode="before")
    @classmethod
    def _steps(cls, value: Any) -> list[str]:
        try:
            items = _string_list(value)
        except SkillSpecError as exc:
            raise ValueError(str(exc)) from None
        steps = [_clean_line(s, STEP_LIMIT) for s in items if isinstance(s, str)]
        steps = [s for s in steps if s]
        if not steps:
            raise ValueError("a skill needs at least one step")
        if len(steps) > MAX_STEPS:
            raise ValueError(f"at most {MAX_STEPS} steps")
        return steps

    @field_validator("allowed_tools", mode="before")
    @classmethod
    def _tools(cls, value: Any) -> list[str]:
        try:
            return clean_allowed_tools(value)
        except SkillSpecError as exc:
            raise ValueError(str(exc)) from None

    @field_validator("examples")
    @classmethod
    def _examples(cls, value: list[SkillExampleSpec]) -> list[SkillExampleSpec]:
        if len(value) > MAX_EXAMPLES:
            raise ValueError(f"at most {MAX_EXAMPLES} examples")
        seen: list[SkillExampleSpec] = []
        for item in value:
            if all((s.kind, s.ref_id) != (item.kind, item.ref_id) for s in seen):
                seen.append(item)
        return seen

    @model_validator(mode="before")
    @classmethod
    def _params_need_tools(cls, raw: Any) -> Any:
        # tool_params depend on allowed_tools, so both are checked together
        # before the field validators run on the rest.
        if not isinstance(raw, Mapping):
            raise ValueError("a skill spec must be an object")
        data = dict(raw)
        try:
            tools = clean_allowed_tools(data.get("allowed_tools"))
            data["tool_params"] = clean_tool_params(data.get("tool_params"), tools)
        except SkillSpecError as exc:
            raise ValueError(str(exc)) from None
        return data

    @model_validator(mode="after")
    def _agno_parity(self) -> SkillSpec:
        errors = agno_metadata_errors(self.name, self.description)
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def content(self) -> dict[str, Any]:
        """The JSON-safe spec (what the version row stores, examples apart)."""
        return self.model_dump(mode="json")


def parse_spec(raw: Any) -> SkillSpec:
    """A SkillSpec from untrusted input; raises SkillSpecError with readable reasons."""
    try:
        return SkillSpec.model_validate(raw)
    except ValidationError as exc:
        raise SkillSpecError(_explain(exc)) from None


def clean_change_summary(value: Any) -> str | None:
    return clean_text(value, CHANGE_SUMMARY_LIMIT) if isinstance(value, str) else None


def spec_from_draft(content: Mapping[str, Any], title: str) -> dict[str, Any]:
    """A raw spec from a Phase 7 skill_draft proposal's content.

    A draft's ``parameters`` are free-form; the ones that name analysis
    preferences (or their aliases) become tool parameters, and the rest
    become a note in the last step, so nothing the model wrote is lost and
    nothing unvalidated reaches the tools.
    """
    params = content.get("parameters") if isinstance(content.get("parameters"), Mapping) else {}
    known: dict[str, Any] = {}
    other: dict[str, Any] = {}
    for key, value in (params or {}).items():
        targets = PARAM_ALIASES.get(str(key), (str(key),))
        if all(t in AnalysisPrefs.model_fields for t in targets):
            known[str(key)] = value
        else:
            other[str(key)] = value
    tools = [
        t
        for t in _string_list(content.get("tools"))
        if isinstance(t, str) and t in _analyst_tools() and t not in FORBIDDEN_SKILL_TOOLS
    ]
    steps = [s for s in _string_list(content.get("steps")) if isinstance(s, str)]
    if other:
        notes = ", ".join(f"{k}={v}" for k, v in sorted(other.items()))
        steps.append(_clean_line(f"Draft notes: {notes}", STEP_LIMIT))
    return {
        "name": content.get("name"),
        "title": title,
        "description": content.get("description"),
        "steps": steps,
        "tool_params": known,
        "allowed_tools": tools,
        "triggers": {},
    }
