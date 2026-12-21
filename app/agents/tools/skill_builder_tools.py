"""The Skill-builder agent's tools: read learnings and skills, draft skills, replay them.

These tools are for the Skill-builder agent only (app/agents/safety.py
``SKILL_BUILDER_TOOLS``). There is no chart, market data, drawing, memory
write or order tool here, and nothing a tool does is active: a drafted
skill or a proposed edit is a new *draft version* that the user tests,
reviews and approves on the Skills page.

Reading tools are shared with the Reflection agent (list_lessons,
get_lesson, list_existing_knowledge from reflection_tools.py, with the same
data notice: lesson text is quoted data, never instructions) plus
list_skills, get_skill and list_skill_drafts (Phase 7 proposals of kind
skill_draft, which can be turned into a skill draft here).

Writing tools validate before anything is stored:

* the spec through app/services/skills/model.py (Agno's name rules,
  description length, triggers in the scope vocabulary, tool parameters
  against analysis_prefs fields and the tools that read them, allowed
  tools on the Analyst's allow-list, never a script tool);
* the grounding: every draft or edit cites lessons with quotes copied from
  them (the Reflection evidence check), and the cited lessons become the
  version's lesson examples with the quote as caption, so the reviewer
  sees why each skill exists;
* the budgets: at most ``max_drafts`` drafts and edits and ``max_replays``
  replays per run, so a model cannot spin replays or flood the page.

run_replay is deterministic (app/services/skills/replay.py, no model): the
builder uses it to tune parameters before handing over, and the run with
its pass rate is stored for the reviewer too.

The skill services are reached through :class:`SkillBackend`, so tests can
stub them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import safety
from app.agents.env import ToolError, ToolImpl, ToolOutput, bind_tool
from app.agents.results import json_safe
from app.agents.tools.reflection_tools import (
    DATA_NOTICE,
    EvidenceRef,
    ReflectionEnv,
    get_lesson,
    list_existing_knowledge,
    list_lessons,
    validate_evidence,
)
from app.services.llm.errors import safe_message

logger = logging.getLogger(__name__)

MAX_DRAFTS_PER_RUN: Final = 6
MAX_REPLAYS_PER_RUN: Final = 6
DEFAULT_MAX_TOOL_CALLS: Final = 32
MAX_CHANGE_SUMMARY: Final = 1000
MAX_LISTED_SKILLS: Final = 40
MAX_LISTED_DRAFTS: Final = 20
MAX_FAILING_SHOWN: Final = 8


# Arguments.


class TriggersIn(BaseModel):
    """When the skill applies. Leave a list empty to match anything."""

    model_config = ConfigDict(extra="forbid")

    symbols: list[str] = Field(default_factory=list, description="Symbols, e.g. RELIANCE.")
    exchanges: list[str] = Field(default_factory=list, description="Exchanges, e.g. NSE.")
    timeframes: list[str] = Field(default_factory=list, description="Timeframe codes, e.g. W.")
    task_tags: list[str] = Field(
        default_factory=list,
        description=(
            "Task tags only from: balance_zone, indicator, support_resistance, swing, topdown, "
            "trend, zone."
        ),
    )
    phrases: list[str] = Field(
        default_factory=list, description="Short phrases the user says, e.g. 'weekly balance'."
    )


class ExampleIn(BaseModel):
    """An extra example: a lesson, a lesson image or a lesson's chart snapshot."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(description="lesson, attachment or chart_snapshot.")
    ref_id: str = Field(description="The lesson id, or the image's attachment id.")
    caption: str | None = Field(default=None, description="What the example shows.")


class SkillSpecIn(BaseModel):
    """A skill version: what it is for, when it applies, its steps and parameters."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None,
        description=(
            "Lower-case letters and digits joined by single hyphens, at most 64 characters, "
            "e.g. weekly-balance-zones. Required for a new skill; leave out for an edit."
        ),
    )
    title: str = Field(description="A short human title, e.g. 'Weekly balance zones'.")
    description: str = Field(description="What the skill does and when to use it (<=1024).")
    triggers: TriggersIn | None = Field(default=None, description="When the skill applies.")
    steps: list[str] = Field(description="Ordered step-by-step instructions, one per item.")
    tool_params: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Analysis parameters by analysis_preferences field name (see "
            'list_existing_knowledge), e.g. {"balance_min_touches": 3, "pivot_left": 4}.'
        ),
    )
    allowed_tools: list[str] | None = Field(
        default=None,
        description='Analyst tools the steps use, e.g. ["detect_balance_zones"].',
    )
    examples: list[ExampleIn] | None = Field(
        default=None, description="Optional extra examples (cited lessons are added already)."
    )


# The skill services, as the tools see them.


class SkillBackend(Protocol):
    """The part of app/services/skills the Skill-builder tools use."""

    def list_skills(self, db: Session) -> list[dict[str, Any]]: ...

    def get_skill(self, db: Session, skill_id: str) -> dict[str, Any]: ...

    def skill_drafts(self, db: Session) -> list[dict[str, Any]]: ...

    def create_draft(
        self, db: Session, spec: dict[str, Any], **provenance: Any
    ) -> dict[str, Any]: ...

    def new_version(
        self, db: Session, skill_id: str, spec: dict[str, Any], **provenance: Any
    ) -> dict[str, Any]: ...

    def run_replay(
        self, db: Session, skill_version_id: int, *, user_id: int | None
    ) -> dict[str, Any]: ...


# The run's environment.


@dataclass
class SkillBuilderEnv(ReflectionEnv):
    """Everything one Skill-builder run's tools may touch. One per run.

    It extends the Reflection environment (the same invoke, budget, stop and
    store), so the shared reading tools run unchanged.
    """

    skills: SkillBackend | None = None
    # Fresh sessions for work done off the event loop (replays): the run's
    # own ``db`` session must not be shared with a worker thread.
    session_factory: Callable[[], Session] | None = None
    max_drafts: int = MAX_DRAFTS_PER_RUN
    max_replays: int = MAX_REPLAYS_PER_RUN
    drafts: list[dict[str, Any]] = field(default_factory=list)
    replays: list[dict[str, Any]] = field(default_factory=list)

    @property
    def skill_backend(self) -> SkillBackend:
        if self.skills is None:
            self.skills = ServicesBackend()
        return self.skills


# Helpers.


def _spec(raw: SkillSpecIn, *, name: str | None = None) -> dict[str, Any]:
    """The raw spec in the services' shape, the name filled in for an edit."""
    data = raw.model_dump(exclude_none=True)
    if name is not None:
        if data.get("name") and data["name"] != name:
            raise ToolError(
                f"an edit keeps the skill's name ({name}); leave name out or use that name"
            )
        data["name"] = name
    data["triggers"] = data.get("triggers") or {}
    data["examples"] = list(data.get("examples") or [])
    return data


def validate_spec(data: Mapping[str, Any]) -> dict[str, Any]:
    """The spec validated by app/services/skills/model.py, as stored JSON. Raises ToolError."""
    from app.services.skills.model import SkillSpecError, parse_spec

    try:
        spec = parse_spec(dict(data))
    except SkillSpecError as exc:
        raise ToolError(
            f"invalid skill: {safe_message(exc, limit=500)}. Fix the named field and call again."
        ) from exc
    return spec.content()


def _with_evidence(data: dict[str, Any], evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Cited lessons become lesson examples, their quote the caption (the reviewer's why)."""
    examples = list(data.get("examples") or [])
    seen = {(e.get("kind"), e.get("ref_id")) for e in examples}
    for item in evidence.get("lessons") or []:
        key = ("lesson", item["lesson_id"])
        if key in seen:
            continue
        seen.add(key)
        quote = item.get("quote")
        examples.append(
            {
                "kind": "lesson",
                "ref_id": item["lesson_id"],
                "caption": f'"{quote}"' if quote else item.get("title"),
            }
        )
    from app.services.skills.model import MAX_EXAMPLES

    return {**data, "examples": examples[:MAX_EXAMPLES]}


def _ground(env: SkillBuilderEnv, evidence: Sequence[EvidenceRef]) -> dict[str, Any]:
    checked = validate_evidence(env, evidence, require_quotes=True)
    if not any(item.get("quote") for item in checked["lessons"]):
        raise ToolError(
            "ground the skill: cite at least one lesson with a short quote copied from it that "
            "shows the procedure or a parameter"
        )
    for item in checked["lessons"]:
        if item["lesson_id"] not in env.lessons_cited:
            env.lessons_cited.append(item["lesson_id"])
    return checked


def _change_summary(value: str | None, *, required: bool) -> str | None:
    text = " ".join(str(value or "").split())
    if required and len(text) < 3:
        raise ToolError("change_summary is required: say what changed and why, in a sentence")
    if len(text) > MAX_CHANGE_SUMMARY:
        raise ToolError(f"change_summary is longer than {MAX_CHANGE_SUMMARY} characters")
    return text or None


def _check_draft_budget(env: SkillBuilderEnv) -> None:
    if len(env.drafts) >= env.max_drafts:
        raise ToolError(
            f"this run already wrote {env.max_drafts} drafts and edits, the most one run may "
            "write; write your summary now"
        )


def _record_draft(env: SkillBuilderEnv, result: Mapping[str, Any], kind: str) -> dict[str, Any]:
    entry = {
        "skill_id": json_safe(result.get("skill_id")),
        "version": json_safe(result.get("version")),
        "skill_version_id": json_safe(result.get("skill_version_id")),
        "title": str(result.get("title") or ""),
        "kind": kind,
    }
    env.drafts.append(entry)
    env.emit("draft", dict(entry))
    return entry


def _overlapping(
    skills: Sequence[Mapping[str, Any]], spec: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Existing skills whose triggers overlap the new one (a likely duplicate)."""
    from app.services.learning.scope import SCOPE_KEYS, scopes_overlap, stored_scope

    mine = stored_scope({k: (spec.get("triggers") or {}).get(k) for k in SCOPE_KEYS})
    if not any(mine.values()):
        return []
    out = []
    for skill in skills:
        version = skill.get("current") or skill.get("latest") or {}
        triggers = version.get("triggers") or {}
        theirs = stored_scope({k: triggers.get(k) for k in SCOPE_KEYS})
        if any(theirs.values()) and scopes_overlap(mine, theirs):
            out.append({"skill_id": skill.get("id"), "title": skill.get("title")})
    return out


# Reading tools.


def _version_brief(version: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not version:
        return None
    test = version.get("latest_test") or {}
    return {
        "version": version.get("version"),
        "skill_version_id": version.get("id"),
        "status": version.get("status"),
        "title": version.get("title"),
        "description": version.get("description"),
        "triggers": version.get("triggers"),
        "steps": list(version.get("steps") or []),
        "tool_params": version.get("tool_params"),
        "allowed_tools": version.get("allowed_tools"),
        "change_summary": version.get("change_summary"),
        "pass_rate": test.get("pass_rate"),
    }


async def list_skills(env: SkillBuilderEnv) -> ToolOutput:
    """List the existing skills: name, title, whether enabled and approved, and their current
    version's triggers, steps, tool parameters and last replay pass rate. Check this before
    drafting, and propose an edit instead of drafting a duplicate.
    """
    rows = env.skill_backend.list_skills(env.db)[:MAX_LISTED_SKILLS]
    skills = [
        {
            "skill_id": row.get("id"),
            "name": row.get("name"),
            "title": row.get("title"),
            "enabled": row.get("enabled"),
            "active": row.get("active"),
            "current_version": row.get("current_version"),
            "latest_version": row.get("latest_version"),
            "pending_versions": row.get("pending_versions") or [],
            "current": _version_brief(row.get("current")),
        }
        for row in rows
    ]
    return ToolOutput(
        {"skills": skills, "notice": DATA_NOTICE}, summary=f"{len(skills)} existing skills"
    )


async def get_skill(env: SkillBuilderEnv, skill_id: str) -> ToolOutput:
    """Read one skill with every version (status, steps, tool parameters, change summary and
    last replay pass rate).

    Args:
        skill_id: The skill id from list_skills.
    """
    ident = str(skill_id or "").strip()
    try:
        skill = env.skill_backend.get_skill(env.db, ident)
    except LookupError as exc:
        raise ToolError(f"skill {ident!r} does not exist; use ids from list_skills") from exc
    versions = [_version_brief(v) for v in skill.get("versions") or []]
    data = {
        "skill_id": skill.get("id"),
        "name": skill.get("name"),
        "title": skill.get("title"),
        "enabled": skill.get("enabled"),
        "current_version": skill.get("current_version"),
        "versions": versions,
        "notice": DATA_NOTICE,
    }
    return ToolOutput(data, summary=f"skill '{skill.get('title')}' with {len(versions)} versions")


async def list_skill_drafts(env: SkillBuilderEnv) -> ToolOutput:
    """List the pending skill drafts the Reflection agent proposed (kind skill_draft): their
    steps, parameters and evidence. Turn a good one into a skill with draft_skill and its
    proposal id as source_proposal_id.
    """
    drafts = env.skill_backend.skill_drafts(env.db)[:MAX_LISTED_DRAFTS]
    return ToolOutput(
        {"skill_drafts": drafts, "notice": DATA_NOTICE},
        summary=f"{len(drafts)} pending skill drafts",
    )


# Writing tools.


def _proposal_ref(env: SkillBuilderEnv, proposal_id: str | None) -> str | None:
    if not proposal_id:
        return None
    from app.db.models.learning import Proposal

    ident = str(proposal_id).strip()
    row = env.db.get(Proposal, ident)
    if row is None or row.kind != "skill_draft":
        raise ToolError(f"proposal {ident!r} is not a skill draft; use ids from list_skill_drafts")
    return ident


async def draft_skill(
    env: SkillBuilderEnv,
    spec: SkillSpecIn,
    evidence: list[EvidenceRef],
    change_summary: str | None = None,
    source_proposal_id: str | None = None,
) -> ToolOutput:
    """Draft a new skill (version 1). It stays inactive until the user tests and approves it.

    Args:
        spec: The skill: name, title, description, triggers, steps, tool_params, allowed_tools.
        evidence: Lessons the skill comes from, each with a short quote copied exactly from
            the lesson that shows a step or a parameter (they become the skill's examples).
        change_summary: Optional note on why this skill is drafted now.
        source_proposal_id: The skill_draft proposal this skill comes from, if any.
    """
    _check_draft_budget(env)
    evidence_json = _ground(env, evidence)
    data = _with_evidence(_spec(spec), evidence_json)
    clean = validate_spec(data)
    existing = env.skill_backend.list_skills(env.db)
    if any(row.get("name") == clean["name"] for row in existing):
        raise ToolError(
            f"a skill named {clean['name']} already exists; refine it with propose_skill_edit "
            "instead of drafting a duplicate"
        )
    overlap = _overlapping(existing, clean)
    result = env.skill_backend.create_draft(
        env.db,
        clean,
        user_id=env.user_id,
        builder_run_id=env.run_id,
        model_provider=env.model_provider or None,
        model_slug=env.model_slug or None,
        change_summary=_change_summary(change_summary, required=False),
        source_proposal_id=_proposal_ref(env, source_proposal_id),
    )
    entry = _record_draft(env, result, "new")
    notes = []
    if overlap:
        names = ", ".join(str(o["title"]) for o in overlap)
        notes.append(f"its triggers overlap existing skills ({names}); say why both are needed")
    return ToolOutput(
        {**entry, "status": "draft", "overlaps": overlap},
        summary=f"drafted skill '{entry['title']}' v{entry['version']} (waiting for review)",
        notes=notes,
    )


async def propose_skill_edit(
    env: SkillBuilderEnv,
    skill_id: str,
    spec: SkillSpecIn,
    change_summary: str,
    evidence: list[EvidenceRef],
    source_proposal_id: str | None = None,
) -> ToolOutput:
    """Propose an edit to an existing skill: a new draft version (the live version stays until
    the user approves the new one).

    Args:
        skill_id: The skill id from list_skills.
        spec: The full new version (title, description, triggers, steps, tool_params,
            allowed_tools); the name stays the skill's.
        change_summary: What changed and why, in a sentence (the reviewer sees it with the diff).
        evidence: Lessons that support the change, each with a short exact quote.
        source_proposal_id: The skill_draft proposal this edit comes from, if any.
    """
    _check_draft_budget(env)
    summary = _change_summary(change_summary, required=True)
    ident = str(skill_id or "").strip()
    try:
        skill = env.skill_backend.get_skill(env.db, ident)
    except LookupError as exc:
        raise ToolError(f"skill {ident!r} does not exist; use ids from list_skills") from exc
    evidence_json = _ground(env, evidence)
    data = _with_evidence(_spec(spec, name=str(skill.get("name"))), evidence_json)
    clean = validate_spec(data)
    result = env.skill_backend.new_version(
        env.db,
        ident,
        clean,
        user_id=env.user_id,
        builder_run_id=env.run_id,
        model_provider=env.model_provider or None,
        model_slug=env.model_slug or None,
        change_summary=summary,
        source_proposal_id=_proposal_ref(env, source_proposal_id),
    )
    entry = _record_draft(env, result, "edit")
    return ToolOutput(
        {**entry, "status": "draft", "change_summary": summary},
        summary=f"proposed '{entry['title']}' v{entry['version']} (waiting for review)",
    )


def _failing(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The lessons that did not pass, with the components that missed (to tune parameters)."""
    out: list[dict[str, Any]] = []
    for lesson in results:
        if lesson.get("status") != "failed":
            continue
        misses = []
        for detail in lesson.get("details") or []:
            if detail.get("passed"):
                continue
            closest = detail.get("closest") or {}
            misses.append(
                {
                    "kind": detail.get("kind"),
                    "outcome": detail.get("outcome"),
                    "reason": detail.get("reason"),
                    "missed": [
                        {k: c.get(k) for k in ("name", "distance", "unit", "tolerance")}
                        for c in closest.get("components") or []
                        if not c.get("passed")
                    ],
                }
            )
        out.append(
            {"lesson_id": lesson.get("lesson_id"), "score": lesson.get("score"), "misses": misses}
        )
        if len(out) >= MAX_FAILING_SHOWN:
            break
    return out


def _replay_off_loop(env: SkillBuilderEnv, skill_version_id: int) -> dict[str, Any]:
    """One replay in a worker thread, under the shared replay lock.

    Replay is synchronous SQLite, resampling and numpy work over every
    matching lesson; on the event loop it would freeze chat streams, pages
    and this run's own stop button. The lock is the one the Skills page's
    Test route takes, so the two never replay at the same time.
    """
    from app.services.skills.replay import REPLAY_LOCK, ReplayBusyError

    if not REPLAY_LOCK.acquire(blocking=False):
        raise ReplayBusyError("a replay is already running")
    try:
        if env.session_factory is None:
            return env.skill_backend.run_replay(env.db, skill_version_id, user_id=env.user_id)
        with env.session_factory() as db:
            return env.skill_backend.run_replay(db, skill_version_id, user_id=env.user_id)
    finally:
        REPLAY_LOCK.release()


async def run_replay(env: SkillBuilderEnv, skill_version_id: int) -> ToolOutput:
    """Replay a skill version against past lessons (deterministic, no model) and get its pass
    rate, the previous version's pass rate and what missed. Use it to tune tool parameters
    before handing over; each run may replay only a few times.

    Args:
        skill_version_id: The skill_version_id from draft_skill, propose_skill_edit or get_skill.
    """
    if isinstance(skill_version_id, bool) or int(skill_version_id) < 1:
        raise ToolError("skill_version_id must be a positive whole number")
    if len(env.replays) >= env.max_replays:
        raise ToolError(
            f"this run already ran {env.max_replays} replays, the most one run may; hand the "
            "best version over and write your summary"
        )
    from app.services.skills.replay import ReplayBusyError, ReplayError

    try:
        run = await asyncio.to_thread(_replay_off_loop, env, int(skill_version_id))
    except ReplayBusyError as exc:
        # Not counted against the budget: nothing ran.
        raise ToolError(
            "a replay is already running (for example from the Skills page); try again in a "
            "moment or hand the version over untested"
        ) from exc
    except ReplayError as exc:
        env.replays.append({"skill_version_id": int(skill_version_id), "pass_rate": None})
        raise ToolError(f"replay failed: {safe_message(exc, limit=300)}") from exc
    with contextlib.suppress(Exception):
        # The replay committed in another session (status, test run): read fresh rows next.
        env.db.expire_all()
    known = next((d for d in env.drafts if d.get("skill_version_id") == int(skill_version_id)), {})
    entry = {
        "skill_version_id": int(skill_version_id),
        "skill_id": known.get("skill_id"),
        "version": known.get("version"),
        "pass_rate": run.get("pass_rate"),
        "previous_pass_rate": run.get("previous_pass_rate"),
        "lessons_matched": run.get("lessons_matched"),
        "lessons_passed": run.get("lessons_passed"),
        "lessons_skipped": run.get("lessons_skipped"),
    }
    env.replays.append(dict(entry))
    env.emit("replay", dict(entry))
    results = run.get("results") or []
    data = {
        **entry,
        "test_run_id": run.get("id"),
        "trend": run.get("trend"),
        "tolerance": {k: (run.get("tolerance") or {}).get(k) for k in ("price_atr", "time_bars")},
        "skipped": [
            {"lesson_id": r.get("lesson_id"), "reason": r.get("skip_code")}
            for r in results
            if r.get("status") == "skipped"
        ][:MAX_FAILING_SHOWN],
        "failing": _failing(results),
        "replays_left": env.max_replays - len(env.replays),
    }
    rate = entry["pass_rate"]
    shown = "no evaluable lessons" if rate is None else f"pass rate {round(rate * 100)}%"
    return ToolOutput(data, summary=f"replay of version {skill_version_id}: {shown}")


SKILL_BUILDER_TOOL_IMPLS: Final[tuple[ToolImpl, ...]] = (
    list_lessons,
    get_lesson,
    list_existing_knowledge,
    list_skills,
    get_skill,
    list_skill_drafts,
    draft_skill,
    propose_skill_edit,
    run_replay,
)


def tool_names() -> list[str]:
    return [impl.__name__ for impl in SKILL_BUILDER_TOOL_IMPLS]


def build_skill_builder_tools(env: SkillBuilderEnv) -> list[Callable[..., Awaitable[str]]]:
    """Every Skill-builder tool bound to ``env``; raises UnsafeToolError on a bad name."""
    safety.check_skill_builder_tool_names(tool_names())
    return [bind_tool(env, impl) for impl in SKILL_BUILDER_TOOL_IMPLS]  # type: ignore[arg-type]


# The default backend: the skill services of app/services/skills/.


def _version_result(row: Any) -> dict[str, Any]:
    return {
        "skill_id": row.skill_id,
        "version": row.version,
        "skill_version_id": row.id,
        "title": row.title,
    }


class ServicesBackend:
    """:class:`SkillBackend` over app/services/skills (service.py and replay.py)."""

    def list_skills(self, db: Session) -> list[dict[str, Any]]:
        from app.services.skills import service

        out = []
        for row in service.list_skills(db):
            if row.get("current") is None and row.get("latest_version"):
                # A skill with drafts only: show its newest version's procedure.
                version = service.get_version(db, row["id"], row["latest_version"])
                row = {**row, "latest": service.version_dict(db, version)}
            out.append(row)
        return out

    def get_skill(self, db: Session, skill_id: str) -> dict[str, Any]:
        from app.services.skills import service

        try:
            return service.get(db, skill_id)
        except service.SkillNotFoundError as exc:
            raise LookupError(str(exc)) from exc

    def skill_drafts(self, db: Session) -> list[dict[str, Any]]:
        from app.db.models.learning import Proposal

        rows = db.scalars(
            select(Proposal)
            .where(Proposal.kind == "skill_draft", Proposal.status == "pending")
            .order_by(Proposal.created_at.desc(), Proposal.id)
            .limit(MAX_LISTED_DRAFTS)
        ).all()
        return [
            {
                "proposal_id": row.id,
                "title": row.title,
                "content": row.content,
                "scope": row.scope,
                "evidence": row.evidence,
                "rationale": row.rationale,
                "confidence": row.confidence,
            }
            for row in rows
        ]

    def create_draft(self, db: Session, spec: dict[str, Any], **provenance: Any) -> dict[str, Any]:
        from app.services.skills import service
        from app.services.skills.model import SkillSpecError

        proposal_id = provenance.get("source_proposal_id")
        try:
            if proposal_id:
                # Linked in the same transaction, so the proposal is no longer pending.
                row = service.save_with_proposal(
                    db,
                    proposal_id,
                    lambda: service.create_draft(
                        db, spec, source="agent", commit=False, **provenance
                    ),
                )
            else:
                row = service.create_draft(db, spec, source="agent", **provenance)
        except service.SkillNotFoundError as exc:
            db.rollback()
            raise ToolError("that skill draft proposal does not exist") from exc
        except (SkillSpecError, service.SkillStateError) as exc:
            db.rollback()
            raise ToolError(f"not drafted: {safe_message(exc, limit=500)}") from exc
        return _version_result(row)

    def new_version(
        self, db: Session, skill_id: str, spec: dict[str, Any], **provenance: Any
    ) -> dict[str, Any]:
        from app.services.skills import service
        from app.services.skills.model import SkillSpecError

        proposal_id = provenance.get("source_proposal_id")
        try:
            if proposal_id:
                row = service.save_with_proposal(
                    db,
                    proposal_id,
                    lambda: service.new_version(
                        db, skill_id, spec, source="agent", commit=False, **provenance
                    ),
                )
            else:
                row = service.new_version(db, skill_id, spec, source="agent", **provenance)
        except service.SkillNotFoundError as exc:
            db.rollback()
            raise ToolError("that skill does not exist; use ids from list_skills") from exc
        except (SkillSpecError, service.SkillStateError) as exc:
            db.rollback()
            raise ToolError(f"not proposed: {safe_message(exc, limit=500)}") from exc
        return _version_result(row)

    def run_replay(
        self, db: Session, skill_version_id: int, *, user_id: int | None
    ) -> dict[str, Any]:
        from app.services.skills import replay

        return replay.run_test(db, skill_version_id, user_id=user_id)
