"""Which approved skills a turn lists, and the followed skill's parameters for the turn.

``select_applicable_skills`` is deterministic, like Phase 7 retrieval:

1. only enabled skills whose current version is approved (loader.py);
2. triggers: non-empty ``symbols``, ``exchanges`` and ``timeframes`` must
   meet the turn (the chart timeframe and the top-down stack); task tags
   and phrases are the *task* triggers: when the user's message names a
   specific task, a skill with task triggers must share a tag or have one
   of its phrases in the message; a general request keeps every skill
   whose chart triggers match (a full analysis covers every task);
3. rank by specificity (scope weights, a phrase hit weighs most), then by
   name, and fit into a token budget, each skill getting a label [S1] ...
   that the context prints and the brief cites.

:class:`TurnSkills` is the turn-scoped state: the skills Agno loaded, the
one the Analyst follows (it called ``get_skill_instructions``), and every
analysis tool call that used that skill's parameters. The parameters
override the saved analysis_prefs for this turn only (never saved). While a
skill is followed its parameters also win over the model's own overrides of
the same keys: a key the model restates with the skill's value is still the
skill's (so the effect is attributed to the skill), and a different value is
overruled and recorded, so an approved version (say min touches 2) is never
silently replaced by a value the model copied from elsewhere. A user who
wants other settings asks for them, and the Analyst then does not follow
the skill for that task. Each use is recorded on the tool result and in the
answer's trace and ``applied`` record, with the source of every parameter.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import SkillExample
from app.services.analysis.prefs import AnalysisPrefs, apply_overrides, effective_value
from app.services.learning import scope as scope_mod
from app.services.skills.loader import LoadedSkill, load_approved
from app.services.skills.markdown import plain_line
from app.services.skills.model import fields_for_tool

logger = logging.getLogger(__name__)

DEFAULT_BUDGET: Final = 700
MAX_LISTED: Final = 5
PHRASE_WEIGHT: Final = 16
GENERAL_TAG: Final = "analysis"
DESCRIPTION_CHARS: Final = 400
# Few-shot example images: at most this many per turn, and only when the
# turn's own images leave room under MAX_TURN_IMAGES.
MAX_EXAMPLE_IMAGES: Final = 2
MAX_TURN_IMAGES: Final = 4


def _tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _norm(text: str | None) -> str:
    # Hyphens, slashes and underscores separate words too ("weekly-box").
    return " ".join(re.sub(r"[\W_]+", " ", str(text or "").lower()).split())


def phrase_hits(phrases: Iterable[str], text: str | None) -> list[str]:
    """The trigger phrases found in ``text`` as whole words (case and punctuation ignored)."""
    haystack = f" {_norm(text)} "
    return [p for p in phrases if _norm(p) and f" {_norm(p)} " in haystack]


def _shorten(text: str, chars: int) -> str:
    if len(text) <= chars:
        return text
    cut = text[: max(0, chars - 3)].rsplit(" ", 1)[0]
    return (cut or text[: chars - 3]).rstrip(" ,;:.") + "..."


def _param_value(value: Any) -> str:
    text = json.dumps(value, separators=(",", ":"), default=str)
    return text if len(text) <= 60 else text[:57] + "..."


@dataclass(slots=True)
class SkillSelection:
    """The skills a turn lists in its context, with labels, and what was left out."""

    items: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    task_tags: list[str] = field(default_factory=list)
    budget: int = DEFAULT_BUDGET
    tokens_used: int = 0
    loaded: list[LoadedSkill] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.items

    def applied_records(self) -> list[dict[str, Any]]:
        """The ``applied.skills`` entries: ids and versions of the listed skills."""
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "version": item["version"],
                "title": item["title"],
                "label": item["label"],
                "followed": False,
            }
            for item in self.items
        ]

    def example_attachment_ids(self, limit: int = MAX_EXAMPLE_IMAGES) -> list[tuple[str, str]]:
        """(skill label, attachment id) of the example images, best ranked skill first."""
        out: list[tuple[str, str]] = []
        for item in self.items:
            for attachment_id in item.get("example_attachment_ids") or []:
                if len(out) >= limit:
                    return out
                out.append((item["label"], attachment_id))
        return out

    def trace(self) -> dict[str, Any]:
        return {
            "listed": [
                {"id": i["id"], "version": i["version"], "score": i["score"]} for i in self.items
            ],
            "skipped": list(self.skipped),
            "tokens": self.tokens_used,
            "budget": self.budget,
        }


def _render(item: LoadedSkill, label: str, score_hits: Sequence[str]) -> str:
    spec = item.spec
    where = scope_mod.describe(spec.triggers.scope())
    lines = [f"Skill {label} '{spec.title}' v{item.version} (skill_name: {spec.name}) [{where}]"]
    # One line: a description with line breaks must not add lines of its own
    # (a "## heading" or a fake rule) to the Skills section of the context.
    # plain_line also strips a leading "## " or "> " that would still open the line.
    lines.append(_shorten(plain_line(spec.description), DESCRIPTION_CHARS))
    if spec.triggers.phrases:
        lines.append("Phrases: " + ", ".join(f'"{p}"' for p in spec.triggers.phrases[:6]))
    if score_hits:
        lines.append("Matched phrases in this request: " + ", ".join(score_hits))
    if spec.tool_params:
        params = ", ".join(f"{k}={_param_value(v)}" for k, v in spec.tool_params.items())
        lines.append(f"Tool parameters when followed: {params}")
    return "\n".join(lines)


def _example_images(db: Session, version_ids: Sequence[int]) -> dict[int, list[str]]:
    if not version_ids:
        return {}
    rows = db.scalars(
        select(SkillExample)
        .where(SkillExample.skill_version_id.in_(list(version_ids)))
        .where(SkillExample.kind == "attachment")
        .order_by(SkillExample.id)
    )
    out: dict[int, list[str]] = {}
    for row in rows:
        out.setdefault(row.skill_version_id, []).append(row.ref_id)
    return out


def select_applicable_skills(
    db: Session,
    symbol: str | None,
    exchange: str | None,
    timeframe: str | Sequence[str] | None,
    task_tags: Iterable[str] | None,
    *,
    text: str | None = None,
    persona: str | None = None,
    budget: int = DEFAULT_BUDGET,
    loaded: list[LoadedSkill] | None = None,
) -> SkillSelection:
    """The approved, enabled skills whose triggers match the turn, ranked and budgeted."""
    timeframes = [timeframe] if isinstance(timeframe, str) else list(timeframe or [])
    tags = sorted({str(t) for t in task_tags or []})
    specific = [t for t in tags if t != GENERAL_TAG]
    filtering = bool(specific) and GENERAL_TAG not in tags
    skills = load_approved(db, persona) if loaded is None else loaded
    result = SkillSelection(task_tags=tags, budget=max(0, budget), loaded=skills)
    ranked: list[tuple[tuple[Any, ...], LoadedSkill, int, list[str]]] = []
    for item in skills:
        triggers = item.spec.triggers
        chart_scope = {**triggers.scope(), "task_tags": []}
        base = scope_mod.match_score(
            chart_scope,
            symbol=symbol,
            exchange=exchange,
            timeframes=timeframes,
            task_tags=[],
            tags_filter=False,
        )
        if base is None:
            continue
        hits = phrase_hits(triggers.phrases, text)
        overlap = scope_mod.expand_tags(triggers.task_tags) & scope_mod.expand_tags(specific)
        has_task = bool(triggers.task_tags or triggers.phrases)
        if has_task and filtering and not overlap and not hits:
            continue
        score = base + scope_mod.WEIGHTS["task_tags"] * min(len(overlap), len(triggers.task_tags))
        if hits:
            score += PHRASE_WEIGHT
        ranked.append(((-score, item.name), item, score, hits))
    ranked.sort(key=lambda entry: entry[0])
    images = _example_images(db, [item.version_id for _, item, _, _ in ranked])
    for _, item, score, hits in ranked:
        if len(result.items) >= MAX_LISTED:
            result.skipped.append({"id": item.skill_id, "reason": "limit"})
            continue
        label = f"[S{len(result.items) + 1}]"
        rendered = _render(item, label, hits)
        cost = _tokens(rendered)
        if result.tokens_used + cost > result.budget:
            result.skipped.append({"id": item.skill_id, "reason": "budget"})
            continue
        result.tokens_used += cost
        result.items.append(
            {
                "id": item.skill_id,
                "name": item.name,
                "title": item.title,
                "version": item.version,
                "version_id": item.version_id,
                "label": label,
                "score": score,
                "phrases_matched": hits,
                "tool_params": dict(item.spec.tool_params),
                "rendered": rendered,
                "tokens": cost,
                "example_attachment_ids": images.get(item.version_id, []),
            }
        )
    return result


def masking_overrides(
    given: Mapping[str, Any],
    added: Mapping[str, Any],
    saved: AnalysisPrefs | None,
    timeframes: Sequence[str] | None,
) -> dict[str, Any]:
    """The model's overrides of other keys that change what a skill key does.

    For each key the model passed that the skill does not set, the call's
    prefs are built with and without it (the skill's values on top, the
    same merge as a live call), and the effective value of every skill key
    is compared on each of the call's timeframes. A key that changes one
    (for example ``balance_min_touches_by_tf`` {"W": 3} under a skill's
    ``balance_min_touches`` 4) is returned with the model's value.
    """
    base = saved if saved is not None else AnalysisPrefs()
    codes: list[str | None] = [str(tf) for tf in timeframes or [] if tf] or [None]
    kept = {k: v for k, v in given.items() if k not in added}
    masked: dict[str, Any] = {}

    def view(overrides: Mapping[str, Any]) -> list[Any] | None:
        known = {k: v for k, v in overrides.items() if k in AnalysisPrefs.model_fields}
        try:
            prefs = apply_overrides(base, known)
        except (ValidationError, ValueError):
            return None
        return [effective_value(prefs, key, code) for key in sorted(added) for code in codes]

    for key in sorted(kept):
        if key not in AnalysisPrefs.model_fields:
            continue
        others = {k: v for k, v in kept.items() if k != key and k not in masked}
        with_key = view({**others, key: kept[key], **added})
        without = view({**others, **added})
        if with_key is not None and without is not None and with_key != without:
            masked[key] = kept[key]
    return masked


@dataclass(slots=True)
class SkillUse:
    """One analysis tool call that used the followed skill's parameters."""

    tool: str
    skill_id: str
    version: int
    params: dict[str, Any]
    # Keys the model passed itself with the skill's value, and keys whose
    # different model value the skill overruled (key -> the model's value).
    restated: list[str] = field(default_factory=list)
    overruled: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tool": self.tool,
            "skill_id": self.skill_id,
            "version": self.version,
            "params": dict(self.params),
        }
        if self.restated:
            out["restated"] = list(self.restated)
        if self.overruled:
            out["overruled"] = dict(self.overruled)
        return out


class TurnSkills:
    """Turn-scoped skill state: what was listed, what was followed, which calls used it."""

    def __init__(self, selection: SkillSelection | None = None) -> None:
        self.selection = selection
        self.followed: list[LoadedSkill] = []
        self.uses: list[SkillUse] = []
        self.dropped: list[dict[str, Any]] = []
        self.example_images: list[dict[str, Any]] = []
        # Per tool: (restated keys, overruled model values) of the last overrides_for.
        self._sources: dict[str, tuple[list[str], dict[str, Any]]] = {}

    @property
    def active(self) -> LoadedSkill | None:
        """The skill whose parameters apply now: the one followed last."""
        return self.followed[-1] if self.followed else None

    def follow(self, item: LoadedSkill) -> None:
        self.followed = [f for f in self.followed if f.skill_id != item.skill_id]
        self.followed.append(item)

    def in_scope(
        self,
        symbol: str | None,
        exchange: str | None,
        timeframes: Sequence[str],
    ) -> bool:
        """Whether the followed skill's chart triggers cover a call on every one of ``timeframes``.

        Selection lists a skill when its triggers meet the chart timeframe
        *or* any top-down timeframe, so a W skill is listed on a 15m chart.
        Its parameters were replayed only inside its triggers, so a call is
        given them only when the call's own symbol, exchange and each of its
        timeframes match (task tags do not narrow a call).
        """
        active = self.active
        if active is None:
            return False
        chart_scope = {**active.spec.triggers.scope(), "task_tags": []}
        codes = [str(tf) for tf in timeframes if tf] or [""]
        return all(
            scope_mod.match_score(
                chart_scope,
                symbol=symbol,
                exchange=exchange,
                timeframes=[code] if code else [],
                task_tags=[],
                tags_filter=False,
            )
            is not None
            for code in codes
        )

    def overrides_for(
        self,
        tool: str,
        explicit: Mapping[str, Any] | None,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        timeframes: Sequence[str] | None = None,
        bars_given: bool = False,
        stack_given: bool = False,
        saved: AnalysisPrefs | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """(overrides for the call, the skill parameters it sets) for an analysis tool.

        Only parameters the tool actually reads are passed. The skill's
        value wins over a model override of the same key: a restated value
        (the same as the skill's) is recorded as the skill's, and a
        different one as overruled (see :meth:`record`). A model override
        of another key that would change the effective value of a skill
        key on the call's timeframes (``saved`` are the saved prefs it is
        measured against) is overruled the same way. The window
        (``bars``) and the stack (``timeframes``) stay the model's when it
        passed them: they say what to look at, not how to measure it. When
        ``timeframes`` is given (the call's resolved target), a call outside
        the skill's trigger scope gets no skill parameters (the model's own
        overrides apply) and the drop is recorded.
        """
        active = self.active
        base = dict(explicit) if explicit else None
        self._sources.pop(tool, None)
        if active is None:
            return base, None
        readable = fields_for_tool(tool)
        skipped = {"analysis_bars"} if bars_given else set()
        if stack_given:
            skipped.add("topdown_stack")
        added = {
            key: value
            for key, value in active.spec.tool_params.items()
            if key in readable and key not in skipped
        }
        if not added:
            return base, None
        if timeframes is not None and not self.in_scope(symbol, exchange, timeframes):
            where = " ".join(str(p) for p in (symbol, exchange, ",".join(timeframes)) if p)
            self.drop(tool, f"out of scope: the skill's triggers do not cover {where}".strip())
            return base, None
        given = dict(base or {})
        restated = sorted(k for k in added if k in given and given[k] == added[k])
        overruled = {k: given[k] for k in sorted(added) if k in given and given[k] != added[k]}
        # A different key can change what a skill key does (a per-timeframe
        # touch count over balance_min_touches, balance_mode over an ATR
        # multiple): compare effective values, and treat a key that changes
        # one like a same-key override.
        for key, value in masking_overrides(given, added, saved, timeframes).items():
            overruled[key] = value
            given.pop(key, None)
        self._sources[tool] = (restated, overruled)
        return {**given, **added}, added

    def record(self, tool: str, added: Mapping[str, Any]) -> dict[str, Any]:
        """Record one use and return the note stored on the tool result."""
        active = self.active
        if active is None:  # pragma: no cover - only called after overrides_for added params
            return {}
        restated, overruled = self._sources.pop(tool, ([], {}))
        self.uses.append(
            SkillUse(tool, active.skill_id, active.version, dict(added), restated, overruled)
        )
        note: dict[str, Any] = {
            "skill_id": active.skill_id,
            "name": active.name,
            "title": active.title,
            "version": active.version,
            "cite_as": active.label,
            "params": dict(added),
            # Where each parameter the skill sets came from in this call.
            "sources": {
                key: ("skill (also passed by you)" if key in restated else "skill") for key in added
            },
        }
        if overruled:
            note["overruled"] = dict(overruled)
            note["note"] = (
                "The followed skill's parameters replaced your overrides of "
                + ", ".join(sorted(overruled))
                + ". If the user asked for other settings, do not follow the skill for this task."
            )
        return note

    def drop(self, tool: str, reason: str) -> None:
        """The skill's parameters could not be used for a call (they did not validate)."""
        active = self.active
        if active is not None:
            self.dropped.append(
                {
                    "tool": tool,
                    "skill_id": active.skill_id,
                    "version": active.version,
                    "reason": reason,
                }
            )

    def applied(self, applied: Mapping[str, Any] | None) -> dict[str, Any]:
        """The answer's ``applied`` record with followed skills and the parameters they set."""
        out = dict(applied or {})
        items = [dict(item) for item in out.get("skills") or []]
        by_id = {item["id"]: item for item in items}
        for skill in self.followed:
            item = by_id.get(skill.skill_id)
            if item is None or item.get("version") != skill.version:
                item = {
                    "id": skill.skill_id,
                    "name": skill.name,
                    "version": skill.version,
                    "title": skill.title,
                    "label": None,
                }
                items.append(item)
                by_id[skill.skill_id] = item
            item["followed"] = True
            params: dict[str, Any] = {}
            for use in self.uses:
                if use.skill_id == skill.skill_id and use.version == skill.version:
                    params.update(use.params)
            item["params"] = params
            item["tools"] = sorted({u.tool for u in self.uses if u.skill_id == skill.skill_id})
        out["skills"] = items
        return out

    def trace(self) -> dict[str, Any]:
        out: dict[str, Any] = self.selection.trace() if self.selection is not None else {}
        out["followed"] = [{"id": s.skill_id, "version": s.version} for s in self.followed]
        out["uses"] = [use.to_dict() for use in self.uses]
        if self.dropped:
            out["dropped"] = list(self.dropped)
        if self.example_images:
            out["example_images"] = list(self.example_images)
        return out


def example_images(
    db: Session,
    selection: SkillSelection | None,
    *,
    user_id: int,
    attachment_service: Any,
    vision: bool,
    images_in_turn: int,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Few-shot example images for this turn: (Agno images, what was sent).

    Sparingly: only with a vision model, at most :data:`MAX_EXAMPLE_IMAGES`,
    and only while the turn's own images (the chart snapshot, the user's
    attachments) leave room under :data:`MAX_TURN_IMAGES`, so examples
    never crowd out what the user sent. Images are loaded through the
    attachment service with the user's id (ownership is checked again); an
    image that cannot be read is skipped.
    """
    if selection is None or not vision or attachment_service is None:
        return [], []
    room = min(MAX_EXAMPLE_IMAGES, MAX_TURN_IMAGES - images_in_turn)
    if room <= 0:
        return [], []
    images: list[Any] = []
    sent: list[dict[str, Any]] = []
    for label, attachment_id in selection.example_attachment_ids(room):
        try:
            (image,) = attachment_service.to_agno_images(db, user_id, [attachment_id])
            row = attachment_service.get_owned(db, user_id, attachment_id)
        except Exception:
            logger.info("Skill example image %s could not be loaded", attachment_id)
            db.rollback()
            continue
        images.append(image)
        sent.append({"label": label, "attachment_id": attachment_id, "caption": row.caption})
    return images, sent
