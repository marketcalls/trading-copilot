"""Deterministic intent routing of chat turns: the Analyst, Reflection or Skill-builder agent.

The Analyst stays at the front: every chat message goes to it unless the
user clearly asks to reflect on what was learned ("reflect on what you
learned", "turn your learnings into rules", "/reflect"). Those go to the
Reflection agent, whose output reaches the user as proposals plus a short
summary in the chat answer. Since Phase 8 a clear request to build skills
("build skills from your recent learnings", "turn my lessons into skills",
"/build-skills") goes to the Skill-builder agent instead; it is checked
before the reflection patterns, which also know the word "skill". Like
reflection, it needs the word itself plus a building verb and (except for
the bare command) a learning source, so trading phrases ("build a
position", "what skills do you have", "use the balance skill") stay with
the Analyst.

Why not an Agno Team (route mode) in Agno 3.0.5? The source was read
(agno/team/_default_tools.py, _response.py, mode.py) and routing stays ours:

* a Team leader is a model call of its own before any member runs, so each
  turn would spend an extra plan request just to decide where to go;
* the choice would be the model's, so a chart question could land on the
  Reflection agent (which files proposals) or a reflection request on the
  Analyst; a few anchored patterns decide this exactly and testably;
* the Team streams ``TeamRunEvent`` frames with member events nested
  inside, which neither the chat runner's consumer nor the run persistence
  understands, and member delegation runs through the leader's tool call,
  so the per-turn tool binding and the two separate allow-lists
  (app/agents/safety.py) would be mixed under one leader;
* streaming itself would work (member runs use ``arun(stream=True)`` when the
  team streams), but the team's optional helpers (follow-ups, parser and
  output models, session names) call ``model.response()`` without
  streaming, which plan models refuse; they are off by default, but one
  setting would break plan users.

So the runner asks :func:`route` first and hands reflection requests to
:func:`run_reflection_turn` and skill requests to
:func:`run_skill_builder_turn`; everything else runs the Analyst as before.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.orm import Session

from app.agents import persistence, sse

if TYPE_CHECKING:
    from app.agents.runner import ActiveTurn, Emit, RunnerDeps, TurnRequest

logger = logging.getLogger(__name__)


class Route(StrEnum):
    ANALYST = "analyst"
    REFLECTION = "reflection"
    SKILL_BUILDER = "skill_builder"


# Longer messages are analysis requests that happen to mention learning.
MAX_ROUTED_CHARS: Final = 300

# Learning objects. Plain "correction", "feedback", "consolidate" and
# "summarize" are everyday trading words (a price correction, a stock that
# consolidates, "summarize the corrections in this downtrend"), so they never
# route on their own: a correction counts only when it is the user's own
# ("my corrections", "the corrections I made").
_LEARN = (
    r"(?:learn(?:ed|t|ings?)?|lessons?|taught|teachings?"
    r"|(?:my|our|your)\s+(?:own\s+)?corrections?"
    r"|(?:the\s+)?corrections?\s+(?:i|we)\s+(?:made|gave|did)"
    r"|what\s+(?:i|we)\s+(?:taught|corrected|showed)(?:\s+you)?)"
)
# "review" is left out on purpose: "review my last correction" is a chart question.
_REFLECT = r"(?:reflect(?:ion)?|generali[sz]e|distil+)"
# Whole words only: "a skill-based level" or "rule-of-thumb zone" names a chart object.
_RULES = r"(?:rules?|best[ -]practices?|memor(?:y|ies)|preferences?|skills?|proposals?)(?![-\w])"
_PRONOUN = r"(?:it|them|that|those|this|these)"

_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A slash command.
        r"^\s*/reflect\b",
        # The bare word, alone: "reflect", "please reflect now.", "reflection".
        r"^\s*(?:please\s+)?(?:reflect(?:ion)?)(?:\s+now)?\s*[.!]*\s*$",
        # "reflect on what you learned", "reflect on recent learnings",
        # "generalise your lessons", "reflect on my corrections".
        rf"\b{_REFLECT}\b(?:\s+\w+){{0,5}}?\s+{_LEARN}\b",
        # "turn / convert / make your learnings into rules".
        rf"\b(?:turn|convert|make|transform|summari[sz]e)\b(?:\s+\w+){{0,4}}?\s+{_LEARN}\s+"
        rf"(?:\w+\s+){{0,2}}?(?:into|to|as)\s+(?:\w+\s+){{0,2}}?{_RULES}\b",
        # "propose rules from my lessons", "build best practices from the corrections I made".
        rf"\b(?:propose|extract|build|create|draft|derive|suggest)\b(?:\s+\w+){{0,3}}?\s+"
        rf"{_RULES}\s+(?:from|based on|out of)\s+(?:\w+\s+){{0,3}}?{_LEARN}\b",
        # "review your lessons and suggest rules": a learning object, then a
        # request for rules in the same message.
        rf"\b{_LEARN}\b.{{0,80}}?\b(?:suggest|propose|draft|derive|extract|write)\b"
        rf"(?:\s+\w+){{0,3}}?\s+{_RULES}\b",
        # "what have you learned? turn it into rules", "what did you learn? write it up as rules".
        rf"\bwhat\s+(?:have\s+|did\s+)?you\s+(?:learned|learnt|learn)\b.*"
        rf"\b(?:into|as)\s+(?:\w+\s+){{0,2}}?{_RULES}\b",
        # "... what you learned ... turn them into rules" in either order.
        rf"\b(?:turn|convert|make)\s+{_PRONOUN}\s+(?:\w+\s+){{0,2}}?into\s+"
        rf"(?:\w+\s+){{0,2}}?{_RULES}\b.*\b{_LEARN}\b",
    )
)

# "don't reflect", "no need to reflect": the user said not to.
_NEGATION: Final = re.compile(
    r"\b(?:don'?t|do not|never|no need to|stop|without)\s+(?:\w+\s+){0,2}?"
    r"(?:reflect|generali[sz]e|turn|convert|propose|extract)\b",
    re.IGNORECASE,
)


# Phase 8: what skills are built from (learning objects plus approved knowledge).
_SOURCE = (
    rf"(?:{_LEARN}|best[ -]practices?|memor(?:y|ies)|(?:skill\s+)?drafts?|knowledge"
    r"|what\s+you(?:'ve|\s+have)?\s+(?:learned|learnt))"
)
_BUILD = (
    r"(?:build|create|draft|make|generate|write|derive|distil+|extract|propose|suggest"
    r"|update|refine|improve)"
)
# "skill" as its own word: not "skill-based" or "skillful".
_SKILLS = r"skills?(?![-\w])"
# What may stand between the verb and "skills": determiners and a few
# adjectives only. Anything else ("make the zones using skills from ...")
# means the verb's object is a chart task, which the Analyst handles.
_SKILL_DET = (
    r"(?:(?:some|new|more|my|the|your|our|a\s+few|a\s+couple\s+of|an?|few|better|fresh|"
    r"updated|improved|own)\s+){0,3}"
)

_SKILL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A slash command: "/build-skills", "/build_skills", "/buildskills".
        r"^\s*/build[-_]?skills\b",
        # The bare request, alone: "build skills", "please build new skills now."
        rf"^\s*(?:please\s+)?(?:build|create|draft|generate)\s+"
        rf"(?:(?:some|new|more|my|the|your)\s+)?{_SKILLS}(?:\s+now)?\s*[.!]*\s*$",
        # "build skills from your recent learnings", "refine my skills based on the lessons".
        # "skills" follows the verb directly (determiners aside), so "update the zones
        # using skills from my lessons" (an analysis request) is not matched.
        rf"\b{_BUILD}\s+{_SKILL_DET}{_SKILLS}\s+(?:from|based on|out of|using)\s+"
        rf"(?:\w+\s+){{0,3}}?{_SOURCE}",
        # "turn my lessons into skills", "convert the skill drafts to skills".
        rf"\b(?:turn|convert|make|transform)\b(?:\s+\w+){{0,4}}?\s+{_SOURCE}\s+"
        rf"(?:\w+\s+){{0,2}}?(?:into|to|as)\s+(?:\w+\s+){{0,2}}?{_SKILLS}\b",
    )
)

# "don't build skills yet", "no need to create skills", "I don't want you to build
# skills from my lessons": a negation up to 30 characters before the verb.
# "don't forget to" and "don't hesitate to" are encouragements, not refusals.
_SKILL_NEGATION: Final = re.compile(
    r"\b(?:don'?t|do not|never|no need to|stop|without)\b(?!\s+(?:forget|hesitate)\b)"
    r".{0,30}?\b(?:build|create|draft|make|generate|turn|convert|refine|update)\b",
    re.IGNORECASE,
)


def route(text: str | None, *, has_attachments: bool = False) -> Route:
    """Where a chat message goes. Reflection or skill building only on a clear request.

    Messages with image attachments always go to the Analyst: the images
    belong to the lesson being taught, and only the Analyst reads them.
    """
    if not text or has_attachments:
        return Route.ANALYST
    cleaned = " ".join(text.split())
    if len(cleaned) > MAX_ROUTED_CHARS:
        return Route.ANALYST
    if any(pattern.search(cleaned) for pattern in _SKILL_PATTERNS):
        # "no need to create skills from the lessons" is not a reflection request either.
        return Route.ANALYST if _SKILL_NEGATION.search(cleaned) else Route.SKILL_BUILDER
    if _NEGATION.search(cleaned):
        return Route.ANALYST
    if any(pattern.search(cleaned) for pattern in _PATTERNS):
        return Route.REFLECTION
    return Route.ANALYST


def is_reflection_request(text: str | None, *, has_attachments: bool = False) -> bool:
    return route(text, has_attachments=has_attachments) is Route.REFLECTION


def is_skill_builder_request(text: str | None, *, has_attachments: bool = False) -> bool:
    return route(text, has_attachments=has_attachments) is Route.SKILL_BUILDER


# The chat side of a reflection run.


_KIND_LABELS: Final[dict[str, str]] = {
    "memory": "Memory",
    "best_practice": "Best practice",
    "preference": "Preference change",
    "skill_draft": "Skill draft",
}
BUSY_TEXT: Final = (
    "A reflection is already running. Wait for it to finish (see Reflection runs on the "
    "Learning page), then ask again."
)


def answer_text(summary: str, proposals: list[dict[str, Any]]) -> str:
    """The chat answer of a reflection: the agent's summary, then its proposals."""
    parts = [summary.strip()] if summary.strip() else []
    if proposals:
        lines = ["**Proposals waiting for your approval** (open the Learning page to review):"]
        for item in proposals:
            label = _KIND_LABELS.get(str(item.get("kind")), "Proposal")
            title = " ".join(str(item.get("title") or "").split())
            lines.append(f"- {label}: {title}")
        parts.append("\n".join(lines))
    elif not parts:
        parts.append("The reflection filed no proposals.")
    return "\n\n".join(parts)


async def run_reflection_turn(
    deps: RunnerDeps,
    db: Session,
    turn: ActiveTurn,
    request: TurnRequest,
    message_id: str,
    emit: Emit,
    outcome: persistence.TurnOutcome | None = None,
) -> persistence.TurnOutcome:
    """Run the Reflection agent for a chat message and store its answer.

    The chat sees ``start``, ``delta``, ``tool_start``/``tool_end`` and one
    ``proposal`` event per filed proposal, then ``done`` (or ``error``). The
    assistant message keeps the summary and the proposal list, and its trace
    names the reflection run. ``outcome`` is the runner's live record: on a
    cancel the runner stores it, so it must already hold what was produced.
    """
    from app.services.learning.reflection_runs import (
        DELTA,
        DONE,
        ERROR,
        PROPOSAL,
        START,
        TOOL_END,
        TOOL_START,
        ReflectionBusyError,
        ReflectionDeps,
        ReflectionRequest,
        ReflectionRunService,
    )

    started = time.perf_counter()
    if outcome is None:
        outcome = persistence.TurnOutcome(status="error")
    outcome.context_trace = {"route": Route.REFLECTION.value}
    service = ReflectionRunService(
        ReflectionDeps(
            session_factory=deps.session_factory,
            llm_service=deps.llm_service,
            clock=deps.clock,
        )
    )
    run_request = ReflectionRequest(
        user_id=request.user_id, trigger="chat", text=request.text, message_id=message_id
    )
    try:
        active = service.begin(run_request)
    except ReflectionBusyError:
        outcome.error = {"code": "busy", "text": BUSY_TEXT}
        outcome.latency_ms = _ms(started)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    # The chat's Stop button stops the run: they share one stop flag, and
    # the chat's backstop cancel reaches the run through this task.
    active.stop = turn.stop
    active.task = asyncio.current_task()
    outcome.context_trace["reflection_run_id"] = active.run_id
    final: dict[str, Any] = {}
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    filed: list[dict[str, Any]] = []

    async def relay(event: str, data: dict[str, Any]) -> None:
        if event == START:
            model = data.get("model") or {}
            outcome.provider, outcome.slug = model.get("provider"), model.get("slug")
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    "route": Route.REFLECTION.value,
                    "run_id": active.run_id,
                },
            )
        elif event == DELTA:
            texts.append(str(data.get("text") or ""))
            await emit(sse.DELTA, data)
        elif event == TOOL_START:
            await emit(sse.TOOL_START, data)
        elif event == TOOL_END:
            tool_calls.append(
                {k: data.get(k) for k in ("call_id", "name", "ok", "summary")} | {"result_id": None}
            )
            await emit(sse.TOOL_END, {**data, "result_id": None})
        elif event == PROPOSAL:
            filed.append({k: data.get(k) for k in ("id", "kind", "title")})
            await emit(sse.PROPOSAL, data)
        elif event in (DONE, ERROR):
            final.update(data, event=event)

    try:
        result = await service.run(active, run_request, relay)
    except asyncio.CancelledError:
        # Stopped by the chat's backstop: the run stored itself, and the
        # runner's cancel path stores this answer from ``outcome``. The
        # proposals already filed exist on the Learning page, so the answer
        # lists them too.
        outcome.status = "stopped"
        outcome.content = answer_text("".join(texts), filed)
        outcome.tool_calls = tool_calls
        outcome.latency_ms = _ms(started)
        raise
    outcome.tool_calls = tool_calls
    outcome.usage = result.usage
    outcome.latency_ms = _ms(started)
    if result.status == "error":
        outcome.status = "error"
        outcome.error = result.error or {"code": sse.MODEL_ERROR, "text": "The reflection failed."}
        outcome.content = "".join(texts)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    outcome.status = "stopped" if result.status == "stopped" else "complete"
    outcome.content = answer_text(result.summary, result.proposals)
    persistence.finish_turn(db, message_id, outcome)
    await emit(
        sse.DONE,
        {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
            "confidence": None,
            "route": Route.REFLECTION.value,
            "run_id": active.run_id,
            "summary": result.summary,
            "proposals": result.proposals,
        },
    )
    return outcome


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


# The chat side of a Skill-builder run.


SKILL_BUSY_TEXT: Final = (
    "A skill-builder run is already running. Wait for it to finish (see the Skills page), "
    "then ask again."
)


def skill_answer_text(
    summary: str, drafts: list[dict[str, Any]], replays: list[dict[str, Any]]
) -> str:
    """The chat answer of a Skill-builder run: the agent's summary, then its drafts."""
    parts = [summary.strip()] if summary.strip() else []
    if drafts:
        rates: dict[Any, Any] = {}
        for item in replays:
            rates[item.get("skill_version_id")] = item.get("pass_rate")
        lines = [
            "**Skill drafts waiting for your review** (open the Skills page to test and approve):"
        ]
        for item in drafts:
            title = " ".join(str(item.get("title") or "").split())
            label = "Edit" if item.get("kind") == "edit" else "New skill"
            line = f"- {label}: {title} v{item.get('version')}"
            rate = rates.get(item.get("skill_version_id"))
            if isinstance(rate, int | float):
                line += f" (replay pass rate {round(rate * 100)}%)"
            lines.append(line)
        parts.append("\n".join(lines))
    elif not parts:
        parts.append("The skill builder drafted no skills.")
    return "\n\n".join(parts)


async def run_skill_builder_turn(
    deps: RunnerDeps,
    db: Session,
    turn: ActiveTurn,
    request: TurnRequest,
    message_id: str,
    emit: Emit,
    outcome: persistence.TurnOutcome | None = None,
) -> persistence.TurnOutcome:
    """Run the Skill-builder agent for a chat message and store its answer.

    The chat sees ``start``, ``delta``, ``tool_start``/``tool_end``, one
    ``draft`` event per drafted version and one ``replay`` event per replay,
    then ``done`` (or ``error``). The assistant message keeps the summary
    and the draft list, and its trace names the builder run.
    """
    from app.services.skills.builder_runs import (
        DELTA,
        DRAFT,
        REPLAY,
        START,
        TOOL_END,
        TOOL_START,
        BuilderDeps,
        BuilderRequest,
        SkillBuilderBusyError,
        SkillBuilderRunService,
    )

    started = time.perf_counter()
    if outcome is None:
        outcome = persistence.TurnOutcome(status="error")
    outcome.context_trace = {"route": Route.SKILL_BUILDER.value}
    service = SkillBuilderRunService(
        BuilderDeps(
            session_factory=deps.session_factory,
            llm_service=deps.llm_service,
            clock=deps.clock,
        )
    )
    run_request = BuilderRequest(user_id=request.user_id, trigger="chat", text=request.text)
    try:
        active = service.begin(run_request)
    except SkillBuilderBusyError:
        outcome.error = {"code": "busy", "text": SKILL_BUSY_TEXT}
        outcome.latency_ms = _ms(started)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    # The chat's Stop button stops the run (one stop flag, one task).
    active.stop = turn.stop
    active.task = asyncio.current_task()
    outcome.context_trace["skill_builder_run_id"] = active.run_id
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    drafted: list[dict[str, Any]] = []
    replays: list[dict[str, Any]] = []

    async def relay(event: str, data: dict[str, Any]) -> None:
        if event == START:
            model = data.get("model") or {}
            outcome.provider, outcome.slug = model.get("provider"), model.get("slug")
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    "route": Route.SKILL_BUILDER.value,
                    "run_id": active.run_id,
                },
            )
        elif event == DELTA:
            texts.append(str(data.get("text") or ""))
            await emit(sse.DELTA, data)
        elif event == TOOL_START:
            await emit(sse.TOOL_START, data)
        elif event == TOOL_END:
            tool_calls.append(
                {k: data.get(k) for k in ("call_id", "name", "ok", "summary")} | {"result_id": None}
            )
            await emit(sse.TOOL_END, {**data, "result_id": None})
        elif event == DRAFT:
            drafted.append(dict(data))
            await emit(sse.SKILL_DRAFT, data)
        elif event == REPLAY:
            replays.append(dict(data))
            await emit(sse.SKILL_REPLAY, data)
        # DONE and ERROR are answered below from the run result.

    try:
        result = await service.run(active, run_request, relay)
    except asyncio.CancelledError:
        outcome.status = "stopped"
        outcome.content = skill_answer_text("".join(texts), drafted, replays)
        outcome.tool_calls = tool_calls
        outcome.latency_ms = _ms(started)
        raise
    outcome.tool_calls = tool_calls
    outcome.usage = result.usage
    outcome.latency_ms = _ms(started)
    if result.status == "error":
        outcome.status = "error"
        outcome.error = result.error or {
            "code": sse.MODEL_ERROR,
            "text": "The skill builder failed.",
        }
        outcome.content = "".join(texts)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    outcome.status = "stopped" if result.status == "stopped" else "complete"
    outcome.content = skill_answer_text(result.summary, result.drafts, result.replays)
    persistence.finish_turn(db, message_id, outcome)
    await emit(
        sse.DONE,
        {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
            "confidence": None,
            "route": Route.SKILL_BUILDER.value,
            "run_id": active.run_id,
            "summary": result.summary,
            "drafts": result.drafts,
            "replays": result.replays,
        },
    )
    return outcome
