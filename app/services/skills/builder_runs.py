"""Skill-builder runs: start one, stream its events, persist it. One run at a time.

A run starts only when the user asks: the Skills page's "Build skills"
button (trigger ``button``) or a chat message the router sends here
(trigger ``chat``). There is no background or scheduled run.

Order of work (as for Reflection runs, app/services/learning/reflection_runs.py):

1. :meth:`SkillBuilderRunService.begin` reserves the single run slot (a
   second request gets :class:`SkillBuilderBusyError`, HTTP 409) and stores
   the ``skill_builder_runs`` row with status ``running``;
2. :meth:`SkillBuilderRunService.run` binds the ``skill_builder`` role's
   model (plan first, the API key only after an auth refusal that produced
   nothing), builds the agent with its own tools and streams Agno events
   into run events;
3. the row is finished with status, summary, model and usage, and the model
   use is recorded.

Run events (``RUN_EVENTS``), in order::

    start -> (delta | tool_start -> tool_end -> [draft | replay]*)* -> done

``error`` replaces ``done`` when the run failed. Payloads: ``start`` {run_id,
trigger, model: {provider, slug} | null}; ``delta`` {text}; ``tool_start``
{call_id, name, args_summary}; ``tool_end`` {call_id, name, ok, summary};
``draft`` {skill_id, version, skill_version_id, title, kind: new | edit};
``replay`` {skill_version_id, pass_rate, previous_pass_rate,
lessons_matched, lessons_passed, lessons_skipped}; ``done`` {run_id, status,
summary, drafts, replays, usage}; ``error`` {run_id, code, text}.

The run executes in its own task, apart from any HTTP response, so a closed
browser tab does not cut it in half; its drafts and row are still stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.agents import skill_builder
from app.agents.analyst import AGNO_USER_ID
from app.agents.tools.reflection_tools import LearningBackend
from app.agents.tools.reflection_tools import ServicesBackend as LearningServices
from app.agents.tools.skill_builder_tools import (
    SkillBackend,
    SkillBuilderEnv,
    build_skill_builder_tools,
)
from app.db.base import utcnow
from app.db.models.learning import BestPractice, Proposal
from app.db.models.lesson import Lesson
from app.db.models.skill import SkillBuilderRun
from app.services.learning.reflection_runs import (
    ActiveRun,
    RunGate,
    _cancel_agno_run,
    _error_for,
    _RunFailedError,
    _tool_result,
    _usage,
    args_summary,
)
from app.services.llm.errors import LLMError, ProviderUnavailableError, safe_message
from app.services.llm.registry import NO_PROVIDER, BoundModel, is_auth_error
from app.services.llm.usage import record_model_use

logger = logging.getLogger(__name__)

Trigger = Literal["button", "chat"]
Emit = Callable[[str, dict[str, Any]], Awaitable[None]]

START: Final = "start"
DELTA: Final = "delta"
TOOL_START: Final = "tool_start"
TOOL_END: Final = "tool_end"
DRAFT: Final = "draft"
REPLAY: Final = "replay"
DONE: Final = "done"
ERROR: Final = "error"
RUN_EVENTS: Final[frozenset[str]] = frozenset(
    {START, DELTA, TOOL_START, TOOL_END, DRAFT, REPLAY, DONE, ERROR}
)

OUTPUT_KIND: Final = "skill_builder_run"
MAX_SUMMARY: Final = 4000
STOP_GRACE_SECONDS: Final = 5.0
BUTTON_PROMPT: Final = (
    "Build skills from my recent learnings: review my lessons, best practices, memories, "
    "existing skills and pending skill drafts, then draft new skills or propose edits to "
    "existing ones, replay them, and leave them for my review."
)
NOTHING_SUMMARY: Final = (
    "There is nothing to build skills from yet: no lessons, best practices or skill drafts. "
    "Correct the Analyst's drawings and explain why; each correction becomes a lesson."
)
ITERATION_BREAK: Final = "\n\n"


class SkillBuilderBusyError(RuntimeError):
    """A Skill-builder run is already running (one at a time)."""


class BuilderGate(RunGate):
    """The single Skill-builder slot of this process (apart from the Reflection slot)."""

    def begin(self, run_id: str) -> ActiveRun:
        current = self.current()
        if current is not None and (current.task is None or not current.task.done()):
            raise SkillBuilderBusyError("a skill-builder run is already running")
        try:
            return super().begin(run_id)
        except RuntimeError as exc:  # lost a race with another begin
            raise SkillBuilderBusyError("a skill-builder run is already running") from exc


GATE: Final = BuilderGate()


@dataclass(slots=True)
class BuilderLimits:
    """Bounds of one run besides the user's Stop."""

    max_tool_calls: int = skill_builder.DEFAULT_TOOL_CALL_LIMIT
    tool_call_grace: int = 3
    max_model_requests: int = 40
    max_seconds: float = 420.0
    max_drafts: int = 6
    max_replays: int = 6


@dataclass(slots=True)
class BuilderRequest:
    """What the user asked for."""

    user_id: int
    trigger: Trigger
    # The user's own chat message (trigger chat); the button uses BUTTON_PROMPT.
    text: str = ""


@dataclass
class BuilderDeps:
    """App-scoped collaborators (from app.state)."""

    session_factory: sessionmaker[Session]
    llm_service: Any
    learning: LearningBackend = field(default_factory=LearningServices)
    skills: SkillBackend | None = None
    clock: Callable[[], Any] | None = None
    limits: BuilderLimits = field(default_factory=BuilderLimits)


@dataclass
class RunResult:
    """How a run ended (also what ``done`` carries)."""

    run_id: str
    status: str = "error"
    summary: str = ""
    drafts: list[dict[str, Any]] = field(default_factory=list)
    replays: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    provider: str | None = None
    slug: str | None = None

    def done_event(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "summary": self.summary,
            "drafts": list(self.drafts),
            "replays": list(self.replays),
            "usage": self.usage,
        }


@dataclass
class _Attempt:
    text: list[str] = field(default_factory=list)
    final_text: str | None = None
    usage: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    stopped: bool = False
    limited: str | None = None
    produced: bool = False
    auth_failed: bool = False
    model_requests: int = 0
    tool_calls_seen: int = 0

    @property
    def content(self) -> str:
        joined = "".join(self.text)
        return joined if joined.strip() else (self.final_text or "")


def format_event(event: str, data: dict[str, Any]) -> str:
    """One SSE frame of a run."""
    if event not in RUN_EVENTS:
        raise ValueError(f"unknown skill-builder event {event!r}")
    body = json.dumps(data, separators=(",", ":"), allow_nan=False, default=str)
    return f"event: {event}\ndata: {body}\n\n"


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _error_event(run_id: str, error: dict[str, Any] | None) -> dict[str, Any]:
    """{run_id, code, text}; ``detail`` repeats the text, as the API's error bodies name it."""
    body = dict(error or {"code": "internal_error", "text": "The skill builder failed."})
    return {"run_id": run_id, **body, "detail": body.get("text")}


# Rows.


def run_dict(row: SkillBuilderRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "trigger": row.trigger,
        "status": row.status,
        "summary": row.summary,
        "model": {"provider": row.model_provider, "slug": row.model_slug}
        if row.model_slug
        else None,
        "usage": row.usage,
        "error": row.error,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


def _drafts_of(db: Session, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    from app.db.models.skill import SkillVersion

    out: dict[str, list[dict[str, Any]]] = {i: [] for i in run_ids}
    if not run_ids:
        return out
    rows = db.scalars(
        select(SkillVersion)
        .where(SkillVersion.builder_run_id.in_(run_ids))
        .order_by(SkillVersion.created_at, SkillVersion.id)
    ).all()
    for row in rows:
        out[str(row.builder_run_id)].append(
            {
                "skill_id": row.skill_id,
                "version": row.version,
                "skill_version_id": row.id,
                "title": row.title,
                "status": row.status,
            }
        )
    return out


def list_runs(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    """Runs newest first, each with the versions it drafted."""
    rows = db.scalars(
        select(SkillBuilderRun)
        .order_by(SkillBuilderRun.started_at.desc(), SkillBuilderRun.id)
        .limit(max(1, min(int(limit), 100)))
    ).all()
    drafts = _drafts_of(db, [r.id for r in rows])
    return [{**run_dict(r), "drafts": drafts.get(r.id, [])} for r in rows]


def get_run(db: Session, run_id: str) -> dict[str, Any] | None:
    row = db.get(SkillBuilderRun, run_id)
    if row is None:
        return None
    return {**run_dict(row), "drafts": _drafts_of(db, [row.id]).get(row.id, [])}


def sweep_interrupted(db: Session) -> int:
    """Mark runs still 'running' from a previous process as errors; returns how many."""
    rows = db.scalars(select(SkillBuilderRun).where(SkillBuilderRun.status == "running")).all()
    for row in rows:
        row.status = "error"
        row.error = {"code": "interrupted", "text": "The app stopped while this run was going."}
        row.finished_at = utcnow()
    if rows:
        db.commit()
    return len(rows)


# The service.


class SkillBuilderRunService:
    def __init__(self, deps: BuilderDeps, gate: RunGate = GATE) -> None:
        self.deps = deps
        self.gate = gate

    def begin(self, request: BuilderRequest) -> ActiveRun:
        """Reserve the run slot and store the row. Raises SkillBuilderBusyError."""
        run_id = str(uuid.uuid4())
        active = self.gate.begin(run_id)
        try:
            with self.deps.session_factory() as db:
                db.add(
                    SkillBuilderRun(
                        id=run_id, trigger=request.trigger, status="running", started_at=utcnow()
                    )
                )
                db.commit()
        except Exception:
            self.gate.end(active)
            raise
        return active

    async def run(self, active: ActiveRun, request: BuilderRequest, emit: Emit) -> RunResult:
        """Do the run reserved by :meth:`begin`; always frees the slot."""
        db = self.deps.session_factory()
        result = RunResult(run_id=active.run_id)
        live: dict[str, Any] = {}
        try:
            return await self._run(db, active, request, emit, result, live)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                db.rollback()
            self._fill(result, live)
            result.status = "stopped"
            with contextlib.suppress(Exception):
                self._finish_row(db, result)
            raise
        except Exception:
            logger.exception("Skill-builder run %s failed", active.run_id)
            with contextlib.suppress(Exception):
                db.rollback()
            self._fill(result, live)
            result.status = "error"
            result.error = {"code": "internal_error", "text": "The skill builder failed."}
            with contextlib.suppress(Exception):
                self._finish_row(db, result)
            await emit(ERROR, _error_event(result.run_id, result.error))
            return result
        finally:
            db.close()
            self.gate.end(active)

    async def _run(
        self,
        db: Session,
        active: ActiveRun,
        request: BuilderRequest,
        emit: Emit,
        result: RunResult,
        live: dict[str, Any],
    ) -> RunResult:
        if not self._has_material(db, request.user_id):
            # Nothing to build from: do not spend a model request.
            await emit(START, {"run_id": result.run_id, "trigger": request.trigger, "model": None})
            result.status = "complete"
            result.summary = NOTHING_SUMMARY
            self._finish_row(db, result)
            await emit(DONE, result.done_event())
            return result
        registry = self.deps.llm_service.registry
        try:
            candidates = await registry.candidates()
            if not candidates:
                raise ProviderUnavailableError(NO_PROVIDER)
        except LLMError as exc:
            return await self._fail(db, result, emit, _error_for(exc, None))
        for index, provider in enumerate(candidates):
            has_next = index < len(candidates) - 1
            try:
                bound = await registry.bind_or_refresh(provider, skill_builder.ROLE)
            except LLMError as exc:
                return await self._fail(db, result, emit, _error_for(exc, None))
            result.provider, result.slug = bound.provider, bound.slug
            await emit(
                START,
                {
                    "run_id": result.run_id,
                    "trigger": request.trigger,
                    "model": {"provider": bound.provider, "slug": bound.slug},
                },
            )
            attempt, env = await self._attempt(db, active, request, bound, emit, live)
            nothing_written = not env.drafts and not env.replays
            if attempt.auth_failed and has_next and not attempt.produced and nothing_written:
                logger.warning("Skill builder: the sign-in was refused; trying the next provider")
                continue
            return await self._complete(db, result, emit, bound, attempt, env)
        return await self._fail(
            db, result, emit, _error_for(ProviderUnavailableError(NO_PROVIDER), None)
        )

    @staticmethod
    def _has_material(db: Session, user_id: int) -> bool:
        lessons = db.scalar(
            select(func.count())
            .select_from(Lesson)
            .where(Lesson.user_id == user_id, Lesson.status != "archived")
        )
        if lessons:
            return True
        practices = db.scalar(select(func.count()).select_from(BestPractice))
        drafts = db.scalar(
            select(func.count())
            .select_from(Proposal)
            .where(Proposal.kind == "skill_draft", Proposal.status == "pending")
        )
        return bool(practices or drafts)

    def _context(self, db: Session, request: BuilderRequest) -> str:
        """The run's facts for the model, fenced as data."""
        from app.db.models.skill import Skill

        last = db.scalar(
            select(SkillBuilderRun)
            .where(SkillBuilderRun.status == "complete")
            .order_by(SkillBuilderRun.finished_at.desc())
            .limit(1)
        )
        limits = self.deps.limits
        facts = {
            "trigger": request.trigger,
            "lessons_total": int(
                db.scalar(
                    select(func.count())
                    .select_from(Lesson)
                    .where(Lesson.user_id == request.user_id)
                )
                or 0
            ),
            "skills_total": int(db.scalar(select(func.count()).select_from(Skill)) or 0),
            "last_skill_build_finished_at": _iso(last.finished_at) if last is not None else None,
            "budgets": {"drafts_and_edits": limits.max_drafts, "replays": limits.max_replays},
        }
        return skill_builder.fence("Skill-builder run", facts)

    def _prompt(self, request: BuilderRequest) -> str:
        if request.trigger == "chat" and request.text.strip():
            return request.text.strip()
        return BUTTON_PROMPT

    async def _attempt(
        self,
        db: Session,
        active: ActiveRun,
        request: BuilderRequest,
        bound: BoundModel,
        emit: Emit,
        live: dict[str, Any],
    ) -> tuple[_Attempt, SkillBuilderEnv]:
        limits = self.deps.limits
        env = SkillBuilderEnv(
            db=db,
            user_id=request.user_id,
            run_id=active.run_id,
            backend=self.deps.learning,
            skills=self.deps.skills,
            session_factory=self.deps.session_factory,
            model_provider=bound.provider,
            model_slug=bound.slug,
            max_tool_calls=limits.max_tool_calls,
            max_drafts=limits.max_drafts,
            max_replays=limits.max_replays,
            clock=self.deps.clock,
            stop=active.stop,
        )
        attempt = _Attempt()
        live["env"], live["attempt"] = env, attempt
        agent = skill_builder.build_agent(
            model=bound.model,
            tools=build_skill_builder_tools(env),
            context_text=self._context(db, request),
            session_id=f"skill-builder-{active.run_id}",
            tool_call_limit=limits.max_tool_calls,
        )
        agno_run_id = str(uuid.uuid4())
        active.agno_run_id = agno_run_id
        try:
            await self._stream(agent, request, agno_run_id, env, active, attempt, emit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt.auth_failed = is_auth_error(exc, bound.auth_statuses) or bound.auth_failed
            attempt.error = _error_for(exc, bound)
        else:
            if attempt.error is not None:
                attempt.auth_failed = bound.auth_failed
                attempt.error = _error_for(_RunFailedError(attempt.error["text"]), bound)
        return attempt, env

    async def _stream(
        self,
        agent: Any,
        request: BuilderRequest,
        agno_run_id: str,
        env: SkillBuilderEnv,
        active: ActiveRun,
        attempt: _Attempt,
        emit: Emit,
    ) -> None:
        stream = agent.arun(
            self._prompt(request),
            stream=True,
            stream_events=True,
            session_id=f"skill-builder-{active.run_id}",
            user_id=AGNO_USER_ID,
            run_id=agno_run_id,
        )
        try:
            async with asyncio.timeout(self.deps.limits.max_seconds):
                await self._consume(stream, agno_run_id, env, active, attempt, emit)
        except TimeoutError:
            attempt.limited = "deadline"
            await _cancel_agno_run(agno_run_id)
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    await closer()

    async def _consume(
        self,
        stream: Any,
        agno_run_id: str,
        env: SkillBuilderEnv,
        active: ActiveRun,
        attempt: _Attempt,
        emit: Emit,
    ) -> None:
        from agno.run.agent import RunEvent

        limits = self.deps.limits
        async for event in stream:
            if active.stop.is_set():
                attempt.stopped = True
                break
            kind = getattr(event, "event", None)
            if kind == RunEvent.run_content.value:
                content = getattr(event, "content", None)
                if isinstance(content, str) and content:
                    attempt.produced = True
                    attempt.text.append(content)
                    await emit(DELTA, {"text": content})
            elif kind == RunEvent.model_request_started.value:
                attempt.model_requests += 1
                if attempt.model_requests > limits.max_model_requests:
                    attempt.limited = "model_requests"
                    await _cancel_agno_run(agno_run_id)
                    break
            elif kind == RunEvent.tool_call_started.value:
                attempt.tool_calls_seen += 1
                if attempt.tool_calls_seen > limits.max_tool_calls + limits.tool_call_grace:
                    attempt.limited = "tool_calls"
                    await _cancel_agno_run(agno_run_id)
                    break
                attempt.produced = True
                if attempt.text and not attempt.text[-1].endswith("\n"):
                    attempt.text.append(ITERATION_BREAK)
                    await emit(DELTA, {"text": ITERATION_BREAK})
                tool = event.tool
                await emit(
                    TOOL_START,
                    {
                        "call_id": tool.tool_call_id,
                        "name": tool.tool_name,
                        "args_summary": args_summary(tool.tool_args),
                    },
                )
            elif kind in (RunEvent.tool_call_completed.value, RunEvent.tool_call_error.value):
                tool = event.tool
                ok, summary = _tool_result(
                    getattr(tool, "result", None) or getattr(event, "error", None)
                )
                if getattr(tool, "tool_call_error", False):
                    ok = False
                await emit(
                    TOOL_END,
                    {
                        "call_id": tool.tool_call_id,
                        "name": tool.tool_name,
                        "ok": ok,
                        "summary": summary,
                    },
                )
                for name, data in env.take_events():
                    await emit(name, data)
            elif kind == RunEvent.run_completed.value:
                attempt.usage = _usage(getattr(event, "metrics", None))
                final = getattr(event, "content", None)
                attempt.final_text = final if isinstance(final, str) else None
            elif kind == RunEvent.run_error.value:
                attempt.error = {
                    "code": "model_error",
                    "text": safe_message(getattr(event, "content", None) or "The model failed."),
                }
            elif kind == RunEvent.run_cancelled.value:
                attempt.stopped = True

    # Endings.

    @staticmethod
    def _fill(result: RunResult, live: dict[str, Any]) -> None:
        env: SkillBuilderEnv | None = live.get("env")
        attempt: _Attempt | None = live.get("attempt")
        if env is not None:
            result.drafts = list(env.drafts)
            result.replays = list(env.replays)
        if attempt is not None:
            result.summary = attempt.content.strip()[:MAX_SUMMARY]
            result.usage = attempt.usage

    def _finish_row(self, db: Session, result: RunResult) -> None:
        row = db.get(SkillBuilderRun, result.run_id)
        if row is None:
            return
        row.status = result.status
        row.summary = result.summary or None
        row.model_provider = result.provider
        row.model_slug = result.slug
        row.usage = result.usage
        row.error = result.error
        row.finished_at = utcnow()
        db.commit()

    async def _complete(
        self,
        db: Session,
        result: RunResult,
        emit: Emit,
        bound: BoundModel,
        attempt: _Attempt,
        env: SkillBuilderEnv,
    ) -> RunResult:
        for name, data in env.take_events():
            await emit(name, data)
        self._fill(result, {"env": env, "attempt": attempt})
        if attempt.error is not None and not attempt.stopped and attempt.limited is None:
            result.status = "error"
            result.error = attempt.error
        else:
            result.status = "stopped" if attempt.stopped or attempt.limited else "complete"
            if attempt.limited is not None:
                result.error = {"code": "limit", "text": _LIMIT_TEXT[attempt.limited]}
        self._finish_row(db, result)
        if attempt.produced or attempt.usage:
            try:
                record_model_use(
                    db, OUTPUT_KIND, result.run_id, bound.provider, bound.slug, attempt.usage
                )
            except ValueError:
                logger.warning("Model use of skill-builder run %s not recorded", result.run_id)
        if result.status == "error":
            await emit(ERROR, _error_event(result.run_id, result.error))
        else:
            await emit(DONE, result.done_event())
        return result

    async def _fail(
        self, db: Session, result: RunResult, emit: Emit, error: dict[str, str]
    ) -> RunResult:
        result.status = "error"
        result.error = error
        db.rollback()
        self._finish_row(db, result)
        await emit(ERROR, _error_event(result.run_id, error))
        return result


_LIMIT_TEXT: Final[dict[str, str]] = {
    "tool_calls": "The run was ended: the model kept calling tools after its budget was used.",
    "model_requests": "The run was ended after too many model requests.",
    "deadline": "The run was ended: it ran longer than allowed.",
}
