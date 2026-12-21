"""Reflection runs: start one, stream its events, persist it. One run at a time.

A run starts only when the user asks: the Learning page's "Reflect on
recent learnings" button (trigger ``button``) or a chat message the router
sends here (trigger ``chat``). There is no background or scheduled run.

Order of work:

1. :meth:`ReflectionRunService.begin` reserves the single run slot (a second
   request gets :class:`ReflectionBusyError`, HTTP 409) and stores the
   ``reflection_runs`` row with status ``running``;
2. :meth:`ReflectionRunService.run` binds the ``reflection`` role's model
   (plan first, the API key only after an auth refusal that produced
   nothing), builds the Reflection agent with its own tools and streams Agno
   events into run events;
3. the row is finished with status, summary, model, usage and the lesson ids
   the run read or cited, and the model use is recorded.

Run events (``RUN_EVENTS``), in order::

    start -> (delta | tool_start -> tool_end -> [proposal]*)* -> done

``error`` replaces ``done`` when the run failed. Payloads: ``start`` {run_id,
trigger, model: {provider, slug} | null}; ``delta`` {text}; ``tool_start``
{call_id, name, args_summary}; ``tool_end`` {call_id, name, ok, summary};
``proposal`` {id, kind, title}; ``done`` {run_id, status, summary,
proposals, lesson_ids, usage}; ``error`` {run_id, code, text}.

The run executes in its own task, apart from any HTTP response, so a closed
browser tab does not cut it in half; its proposals and row are still stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.agents import reflection
from app.agents.analyst import AGNO_USER_ID
from app.agents.tools.reflection_tools import (
    LearningBackend,
    ReflectionEnv,
    ServicesBackend,
    build_reflection_tools,
)
from app.db.base import utcnow
from app.db.models.learning import Proposal, ReflectionRun
from app.db.models.lesson import Lesson
from app.services.llm.errors import (
    CredentialUnavailableError,
    LLMError,
    ProviderUnavailableError,
    plan_failure,
    safe_message,
)
from app.services.llm.registry import NO_PROVIDER, BoundModel, is_auth_error
from app.services.llm.usage import record_model_use

logger = logging.getLogger(__name__)

Trigger = Literal["button", "chat"]
Emit = Callable[[str, dict[str, Any]], Awaitable[None]]

START: Final = "start"
DELTA: Final = "delta"
TOOL_START: Final = "tool_start"
TOOL_END: Final = "tool_end"
PROPOSAL: Final = "proposal"
DONE: Final = "done"
ERROR: Final = "error"
RUN_EVENTS: Final[frozenset[str]] = frozenset(
    {START, DELTA, TOOL_START, TOOL_END, PROPOSAL, DONE, ERROR}
)

OUTPUT_KIND: Final = "reflection_run"
MAX_SUMMARY: Final = 4000
MAX_ARGS_SUMMARY: Final = 160
STOP_GRACE_SECONDS: Final = 5.0
BUTTON_PROMPT: Final = (
    "Reflect on my recent learnings: review my lessons, compare them with what is already "
    "known, and file proposals for my approval."
)
NO_LESSONS_SUMMARY: Final = (
    "There are no lessons to reflect on yet. Correct the Analyst's drawings, explain why, "
    "or use Teach mode; each correction becomes a lesson."
)
# Separator between the text of two model iterations of one run (as in the chat runner).
ITERATION_BREAK: Final = "\n\n"


class ReflectionBusyError(RuntimeError):
    """A reflection run is already running (one at a time)."""


@dataclass(slots=True)
class ReflectionLimits:
    """Bounds of one run besides the user's Stop."""

    max_tool_calls: int = reflection.DEFAULT_TOOL_CALL_LIMIT
    tool_call_grace: int = 3
    max_model_requests: int = 30
    max_seconds: float = 300.0


@dataclass(slots=True)
class ReflectionRequest:
    """What the user asked for."""

    user_id: int
    trigger: Trigger
    # The user's own chat message (trigger chat); the button uses BUTTON_PROMPT.
    text: str = ""
    since: str | None = None
    symbol: str | None = None
    timeframe: str | None = None
    # The assistant chat message that shows a chat-triggered run.
    message_id: str | None = None


@dataclass
class ActiveRun:
    """The running reflection, as stop and the busy check find it."""

    run_id: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    agno_run_id: str | None = None
    task: asyncio.Task[Any] | None = None


class RunGate:
    """The single reflection slot of this process (the app has one local user)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: ActiveRun | None = None

    def begin(self, run_id: str) -> ActiveRun:
        with self._lock:
            current = self._active
            if current is not None and (current.task is None or not current.task.done()):
                raise ReflectionBusyError("a reflection run is already running")
            self._active = ActiveRun(run_id=run_id)
            return self._active

    def end(self, active: ActiveRun) -> None:
        with self._lock:
            if self._active is active:
                self._active = None

    def current(self) -> ActiveRun | None:
        with self._lock:
            return self._active

    async def stop(self, run_id: str | None = None) -> ActiveRun | None:
        """Ask the running reflection (or the one named ``run_id``) to stop."""
        active = self.current()
        if active is None or (run_id is not None and active.run_id != run_id):
            return None
        active.stop.set()
        if active.agno_run_id:
            await _cancel_agno_run(active.agno_run_id)
        task = active.task
        if task is not None and not task.done():
            # Backstop: a model stream that sends nothing would never reach a stop check.
            asyncio.get_running_loop().call_later(
                STOP_GRACE_SECONDS, lambda: None if task.done() else task.cancel()
            )
        return active


GATE: Final = RunGate()


@dataclass
class ReflectionDeps:
    """App-scoped collaborators (from app.state)."""

    session_factory: sessionmaker[Session]
    llm_service: Any
    backend: LearningBackend = field(default_factory=ServicesBackend)
    clock: Callable[[], Any] | None = None
    limits: ReflectionLimits = field(default_factory=ReflectionLimits)


@dataclass
class RunResult:
    """How a run ended (also what ``done`` carries)."""

    run_id: str
    status: str = "error"
    summary: str = ""
    proposals: list[dict[str, Any]] = field(default_factory=list)
    lesson_ids: list[str] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    provider: str | None = None
    slug: str | None = None

    def done_event(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "summary": self.summary,
            "proposals": list(self.proposals),
            "lesson_ids": list(self.lesson_ids),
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
        raise ValueError(f"unknown reflection event {event!r}")
    body = json.dumps(data, separators=(",", ":"), allow_nan=False, default=str)
    return f"event: {event}\ndata: {body}\n\n"


def args_summary(args: dict[str, Any] | None) -> str:
    """A short line of a tool's arguments (lists and objects are only counted)."""
    if not args:
        return ""
    parts: list[str] = []
    for key, value in args.items():
        if value is None:
            continue
        if isinstance(value, list):
            text = f"[{len(value)} items]"
        elif isinstance(value, dict):
            text = "{...}"
        else:
            text = str(value)
        parts.append(f"{key}={text[:40]}")
    line = ", ".join(parts)
    return line if len(line) <= MAX_ARGS_SUMMARY else line[: MAX_ARGS_SUMMARY - 3] + "..."


def _tool_result(raw: Any) -> tuple[bool, str]:
    """(ok, summary) from a tool's JSON answer, or from an Agno error text."""
    if isinstance(raw, str):
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if isinstance(body, dict):
            error = body.get("error") if isinstance(body.get("error"), dict) else {}
            text = body.get("summary") or error.get("message") or ""
            return bool(body.get("ok")), safe_message(str(text), limit=300) if text else ""
    return False, safe_message(raw or "tool failed", limit=300)


def _usage(metrics: Any) -> dict[str, Any] | None:
    if metrics is None:
        return None
    out: dict[str, Any] = {}
    for name in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens"):
        value = getattr(metrics, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            out[name] = value
    return out or None


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


# Rows.


def run_dict(row: ReflectionRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "trigger": row.trigger,
        "status": row.status,
        "summary": row.summary,
        "lesson_ids": list(row.lesson_ids or []),
        "model": {"provider": row.model_provider, "slug": row.model_slug}
        if row.model_slug
        else None,
        "usage": row.usage,
        "error": row.error,
        "message_id": row.message_id,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


def _proposal_refs(db: Session, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {i: [] for i in run_ids}
    if not run_ids:
        return out
    rows = db.scalars(
        select(Proposal)
        .where(Proposal.reflection_run_id.in_(run_ids))
        .order_by(Proposal.created_at, Proposal.id)
    ).all()
    for row in rows:
        out[str(row.reflection_run_id)].append(
            {"id": row.id, "kind": row.kind, "title": row.title, "status": row.status}
        )
    return out


def list_runs(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    """Runs newest first, each with its proposals (id, kind, title, status)."""
    rows = db.scalars(
        select(ReflectionRun)
        .order_by(ReflectionRun.started_at.desc(), ReflectionRun.id)
        .limit(max(1, min(int(limit), 100)))
    ).all()
    refs = _proposal_refs(db, [r.id for r in rows])
    return [_with_proposals(run_dict(r), refs.get(r.id, [])) for r in rows]


def _with_proposals(run: dict[str, Any], proposals: list[dict[str, Any]]) -> dict[str, Any]:
    # proposal_ids lets a polling page fetch each new proposal card.
    return {**run, "proposals": proposals, "proposal_ids": [p["id"] for p in proposals]}


def get_run(db: Session, run_id: str) -> dict[str, Any] | None:
    row = db.get(ReflectionRun, run_id)
    if row is None:
        return None
    return _with_proposals(run_dict(row), _proposal_refs(db, [row.id]).get(row.id, []))


def sweep_interrupted(db: Session) -> int:
    """Mark runs still 'running' from a previous process as errors; returns how many.

    Called at startup, when no run can be alive yet: a row left 'running'
    died with the previous process and would otherwise block nothing but
    confuse the runs list forever.
    """
    rows = db.scalars(select(ReflectionRun).where(ReflectionRun.status == "running")).all()
    for row in rows:
        row.status = "error"
        row.error = {"code": "interrupted", "text": "The app stopped while this run was going."}
        row.finished_at = utcnow()
    if rows:
        db.commit()
    return len(rows)


def _last_finished(db: Session) -> ReflectionRun | None:
    return db.scalar(
        select(ReflectionRun)
        .where(ReflectionRun.status == "complete")
        .order_by(ReflectionRun.finished_at.desc())
        .limit(1)
    )


# The service.


class ReflectionRunService:
    def __init__(self, deps: ReflectionDeps, gate: RunGate = GATE) -> None:
        self.deps = deps
        self.gate = gate

    def begin(self, request: ReflectionRequest) -> ActiveRun:
        """Reserve the run slot and store the row. Raises ReflectionBusyError."""
        run_id = str(uuid.uuid4())
        active = self.gate.begin(run_id)
        try:
            with self.deps.session_factory() as db:
                db.add(
                    ReflectionRun(
                        id=run_id,
                        trigger=request.trigger,
                        status="running",
                        lesson_ids=[],
                        message_id=request.message_id,
                        started_at=utcnow(),
                    )
                )
                db.commit()
        except Exception:
            self.gate.end(active)
            raise
        return active

    async def run(self, active: ActiveRun, request: ReflectionRequest, emit: Emit) -> RunResult:
        """Do the run reserved by :meth:`begin`; always frees the slot."""
        db = self.deps.session_factory()
        result = RunResult(run_id=active.run_id)
        live: dict[str, Any] = {}
        try:
            return await self._run(db, active, request, emit, result, live)
        except asyncio.CancelledError:
            # The stop backstop or shutdown: keep what was produced.
            with contextlib.suppress(Exception):
                db.rollback()
            self._fill(result, live)
            result.status = "stopped"
            with contextlib.suppress(Exception):
                self._finish_row(db, result)
            raise
        except Exception:
            logger.exception("Reflection run %s failed", active.run_id)
            with contextlib.suppress(Exception):
                db.rollback()
            self._fill(result, live)
            result.status = "error"
            result.error = {"code": "internal_error", "text": "The reflection failed unexpectedly."}
            with contextlib.suppress(Exception):
                self._finish_row(db, result)
            await emit(ERROR, {"run_id": result.run_id, **result.error})
            return result
        finally:
            db.close()
            self.gate.end(active)

    async def _run(
        self,
        db: Session,
        active: ActiveRun,
        request: ReflectionRequest,
        emit: Emit,
        result: RunResult,
        live: dict[str, Any],
    ) -> RunResult:
        if not self._has_lessons(db, request.user_id):
            # Nothing to generalise from: do not spend a model request.
            await emit(START, {"run_id": result.run_id, "trigger": request.trigger, "model": None})
            result.status = "complete"
            result.summary = NO_LESSONS_SUMMARY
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
                bound = await registry.bind_or_refresh(provider, reflection.ROLE)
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
            if attempt.auth_failed and has_next and not attempt.produced and not env.proposals:
                logger.warning("Reflection: the sign-in was refused; trying the next provider")
                continue
            return await self._complete(db, result, emit, bound, attempt, env)
        return await self._fail(
            db, result, emit, _error_for(ProviderUnavailableError(NO_PROVIDER), None)
        )

    @staticmethod
    def _has_lessons(db: Session, user_id: int) -> bool:
        count = db.scalar(
            select(func.count())
            .select_from(Lesson)
            .where(Lesson.user_id == user_id, Lesson.status != "archived")
        )
        return bool(count)

    def _context(self, db: Session, request: ReflectionRequest) -> str:
        """The run's facts for the model, fenced as data."""
        last = _last_finished(db)
        since_last = None
        if last is not None and last.finished_at is not None:
            since_last = db.scalar(
                select(func.count())
                .select_from(Lesson)
                .where(Lesson.user_id == request.user_id, Lesson.updated_at >= last.finished_at)
            )
        total = db.scalar(
            select(func.count()).select_from(Lesson).where(Lesson.user_id == request.user_id)
        )
        facts = {
            "trigger": request.trigger,
            "filters": {
                k: v
                for k, v in (
                    ("since", request.since),
                    ("symbol", request.symbol),
                    ("timeframe", request.timeframe),
                )
                if v
            },
            "lessons_total": int(total or 0),
            "last_reflection_finished_at": _iso(last.finished_at) if last is not None else None,
            "lessons_changed_since_last_reflection": since_last,
        }
        return reflection.fence("Reflection run", facts)

    def _prompt(self, request: ReflectionRequest) -> str:
        if request.trigger == "chat" and request.text.strip():
            return request.text.strip()
        return BUTTON_PROMPT

    async def _attempt(
        self,
        db: Session,
        active: ActiveRun,
        request: ReflectionRequest,
        bound: BoundModel,
        emit: Emit,
        live: dict[str, Any],
    ) -> tuple[_Attempt, ReflectionEnv]:
        limits = self.deps.limits
        env = ReflectionEnv(
            db=db,
            user_id=request.user_id,
            run_id=active.run_id,
            backend=self.deps.backend,
            model_provider=bound.provider,
            model_slug=bound.slug,
            max_tool_calls=limits.max_tool_calls,
            clock=self.deps.clock,
            stop=active.stop,
        )
        attempt = _Attempt()
        live["env"], live["attempt"] = env, attempt
        agent = reflection.build_agent(
            model=bound.model,
            tools=build_reflection_tools(env),
            context_text=self._context(db, request),
            session_id=f"reflection-{active.run_id}",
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
                # Agno reports a failed streamed request as a run error event;
                # the response tap knows the status behind it.
                attempt.auth_failed = bound.auth_failed
                attempt.error = _error_for(_RunFailedError(attempt.error["text"]), bound)
        return attempt, env

    async def _stream(
        self,
        agent: Any,
        request: ReflectionRequest,
        agno_run_id: str,
        env: ReflectionEnv,
        active: ActiveRun,
        attempt: _Attempt,
        emit: Emit,
    ) -> None:
        stream = agent.arun(
            self._prompt(request),
            stream=True,
            stream_events=True,
            session_id=f"reflection-{active.run_id}",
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
        env: ReflectionEnv,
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
        env: ReflectionEnv | None = live.get("env")
        attempt: _Attempt | None = live.get("attempt")
        if env is not None:
            result.proposals = list(env.proposals)
            result.lesson_ids = env.lesson_ids()
        if attempt is not None:
            result.summary = attempt.content.strip()[:MAX_SUMMARY]
            result.usage = attempt.usage

    def _finish_row(self, db: Session, result: RunResult) -> None:
        row = db.get(ReflectionRun, result.run_id)
        if row is None:
            return
        row.status = result.status
        row.summary = result.summary or None
        row.lesson_ids = list(result.lesson_ids)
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
        env: ReflectionEnv,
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
                logger.warning(
                    "Model use of reflection run %s could not be recorded", result.run_id
                )
        if result.status == "error":
            await emit(ERROR, {"run_id": result.run_id, **(result.error or {})})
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
        await emit(ERROR, {"run_id": result.run_id, **error})
        return result


_LIMIT_TEXT: Final[dict[str, str]] = {
    "tool_calls": "The run was ended: the model kept calling tools after its budget was used.",
    "model_requests": "The run was ended after too many model requests.",
    "deadline": "The run was ended: it ran longer than allowed.",
}


class _RunFailedError(Exception):
    """A run error event, as an exception for the shared error mapping."""


async def _cancel_agno_run(run_id: str) -> None:
    """Ask Agno to cancel a run; a failure only means it already ended."""
    from agno.agent import Agent

    with contextlib.suppress(Exception):
        await Agent.acancel_run(run_id)


def _error_for(exc: BaseException, bound: BoundModel | None) -> dict[str, str]:
    """An error payload for a failed run; never carries a credential."""
    if isinstance(exc, ProviderUnavailableError):
        if str(exc) == NO_PROVIDER:
            return {
                "code": "not_signed_in",
                "text": "Not signed in: sign in with ChatGPT (or add an OpenAI API key) on the "
                "Settings page, then try again.",
            }
        return {"code": "no_models", "text": safe_message(exc)}
    if isinstance(exc, CredentialUnavailableError):
        return {"code": "credential_unavailable", "text": safe_message(exc)}
    if bound is not None and bound.auth_failed:
        return {
            "code": "not_signed_in",
            "text": bound.failure_sentence() or "The model provider refused the sign-in.",
        }
    # The same mapping as the Analyst runner: a plan code from the response
    # tap, or the usage limit implied by the upstream text, gets the app's
    # sentence (with the reset time when known), never the developer text.
    wiring = getattr(bound.model, "copilot_wiring", None) if bound is not None else None
    tap = getattr(wiring, "tap", None)
    plan = wiring.policy.plan_errors if wiring is not None else True
    mapped = plan_failure(safe_message(exc) or None, tap, plan=plan)
    if mapped is not None:
        return mapped
    return {"code": "model_error", "text": safe_message(exc) or "The model request failed."}
