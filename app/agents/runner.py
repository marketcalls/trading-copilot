"""Run one chat turn: context, model, Agno stream, SSE events, persistence.

A turn runs in its own asyncio task and pushes SSE events into a queue that
the HTTP response drains. Running apart from the response means a closed
browser tab does not cut a turn in half: the answer, its tool results and
its trace are still stored. ``POST /api/chat/{session_id}/stop`` sets the
turn's stop flag, asks Agno to cancel the run, and cancels the task after a
short grace period if the model stream does not end by itself.

Order of work in a turn:

1. store the user message and an empty assistant message (status streaming);
2. bind the analyst model (plan first, API key fallback on auth refusals
   only), gate the snapshot on vision, emit ``start`` (and ``warning``);
3. build the per-turn context and the tools bound to this turn;
4. stream Agno events into ``delta``, ``tool_start``/``tool_end`` and the
   side events tools raised (``block``, ``annotations``, ``chart_changed``);
5. parse the brief, store the full trace, record the model use, emit ``done``
   (or ``error``).

What the turn has produced so far lives on a ``_Live`` record that run()
owns, so the cancel path (the Stop backstop, shutdown) stores the partial
answer with its full trace instead of an empty row.

Text of separate model iterations (a short preamble before a tool call,
then the brief after it) is joined with a blank line, because Agno and the
deltas would otherwise run "...first." straight into "## Facts" and the
brief parser would lose the Facts section.

A turn is bounded three ways besides the user's Stop: the tool-call budget
(refused calls past it, then the run is cancelled after a small grace), a
cap on model round trips, and a wall-clock deadline (TurnLimits).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy.orm import Session, sessionmaker

from app.agents import analyst, brief, persistence, research, sse
from app.agents.context import TurnContext, build_context
from app.agents.env import AttachedImage, ToolEnv, TurnLimits
from app.agents.results import ToolResultStore, json_safe
from app.agents.tools import build_tools
from app.db.models import ChatSession
from app.services.attachments.prompt import IMAGES_ONLY_TEXT, attachments_context
from app.services.llm import discovery
from app.services.llm.errors import (
    API_KEY_ACTION,
    CredentialUnavailableError,
    LLMError,
    PlanRequestError,
    ProviderUnavailableError,
    explain_failure,
    plan_error_sentence,
    safe_message,
)
from app.services.llm.registry import NO_PROVIDER, BoundModel, is_auth_error
from app.services.llm.usage import record_model_use
from app.services.llm.usage_limit import code_from_text, is_limit_code

logger = logging.getLogger(__name__)

STOP_GRACE_SECONDS: Final = 5.0
MAX_ARGS_SUMMARY: Final = 160
OUTPUT_KIND: Final = "chat_message"

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class TurnRequest:
    user_id: int
    session_id: str
    text: str
    symbol: str
    exchange: str
    timeframe: str | None = None
    image: AttachedImage | None = None
    # The user wanted the chart image but the browser did not attach one
    # because it believed the model cannot see images. The server checks the
    # model itself: a no_vision warning when it is blind, an
    # image_not_attached warning when it can see after all, so an image is
    # never dropped silently.
    image_requested: bool = False
    # The browser's live visible range of the active pane (validated).
    visible_range: tuple[int, int] | None = None
    # Image attachments of the message (validated by the route: owned,
    # unsent, within the limits). They are claimed for the stored user
    # message, sent to the model only when it has vision, and never dropped
    # silently: a blind model gets a no_vision warning naming them.
    attachment_ids: list[str] = field(default_factory=list)
    # The answer this message sends images again for (after a switch to a
    # vision model); recorded in the answer's context trace.
    resend_of: str | None = None


@dataclass
class ActiveTurn:
    """A running turn, as /stop finds it."""

    session_id: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    message_id: str | None = None
    run_id: str | None = None
    task: asyncio.Task[None] | None = None


class TurnBusyError(RuntimeError):
    """The session already has a turn running."""


class TurnRegistry:
    """Running turns by session id. One turn per session at a time."""

    def __init__(self) -> None:
        self._turns: dict[str, ActiveTurn] = {}

    def begin(self, session_id: str) -> ActiveTurn:
        current = self._turns.get(session_id)
        if current is not None and (current.task is None or not current.task.done()):
            raise TurnBusyError("an answer is still being written in this chat")
        turn = ActiveTurn(session_id=session_id)
        self._turns[session_id] = turn
        return turn

    def end(self, turn: ActiveTurn) -> None:
        if self._turns.get(turn.session_id) is turn:
            del self._turns[turn.session_id]

    def get(self, session_id: str) -> ActiveTurn | None:
        return self._turns.get(session_id)

    def session_ids(self) -> list[str]:
        return list(self._turns)

    async def stop(self, session_id: str) -> ActiveTurn | None:
        turn = self._turns.get(session_id)
        if turn is None:
            return None
        turn.stop.set()
        if turn.run_id:
            from agno.agent import Agent

            await Agent.acancel_run(turn.run_id)
        task = turn.task
        if task is not None and not task.done():
            # Backstop: a model stream that sends nothing for a while would
            # never reach the next stop check.
            asyncio.get_running_loop().call_later(
                STOP_GRACE_SECONDS, lambda: None if task.done() else task.cancel()
            )
        return turn


@dataclass
class RunnerDeps:
    """App-scoped collaborators of the runner (from app.state)."""

    session_factory: sessionmaker[Session]
    llm_service: Any
    ohlcv: Any
    settings_service: Any
    data_dir: Path | None
    catalog: Any = None
    gateway: Any = None
    market: Any = None
    clock: Callable[[], datetime] | None = None
    history_floor: Any = None
    limits: TurnLimits = field(default_factory=TurnLimits)


def args_summary(args: Mapping[str, Any] | None) -> str:
    """A short, human-readable line of a tool's arguments."""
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


def parse_tool_result(raw: Any) -> dict[str, Any]:
    """result_id, ok and summary from a tool's JSON answer (or an Agno error text)."""
    if isinstance(raw, str):
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if isinstance(body, dict):
            error = body.get("error") if isinstance(body.get("error"), dict) else {}
            return {
                "result_id": body.get("result_id"),
                "ok": bool(body.get("ok")),
                "summary": str(body.get("summary") or error.get("message") or "")[:300],
            }
    return {"result_id": None, "ok": False, "summary": safe_message(raw or "tool failed")}


def usage_of(metrics: Any) -> dict[str, Any] | None:
    if metrics is None:
        return None
    out: dict[str, Any] = {}
    for name in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens"):
        value = getattr(metrics, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            out[name] = value
    return out or None


# Separator between the text of two model iterations of one run.
ITERATION_BREAK: Final = "\n\n"


@dataclass
class _Attempt:
    """What one model attempt produced."""

    text: list[str] = field(default_factory=list)
    final_text: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    stopped: bool = False
    produced: bool = False
    auth_failed: bool = False
    model_requests: int = 0
    tool_calls_seen: int = 0
    # Why the runner ended the run itself: "tool_calls", "model_requests"
    # or "deadline"; None when the model finished or the user stopped.
    limited: str | None = None

    @property
    def content(self) -> str:
        joined = "".join(self.text)
        return joined if joined.strip() else (self.final_text or "")

    def needs_break(self) -> bool:
        """True when streamed text does not end a line (a new iteration starts)."""
        return bool(self.text) and not self.text[-1].endswith("\n")


@dataclass
class _Live:
    """What a turn has produced so far, reachable from run()'s cancel handler."""

    started: float
    outcome: persistence.TurnOutcome = field(
        default_factory=lambda: persistence.TurnOutcome(status="error")
    )
    message_id: str | None = None
    bound: BoundModel | None = None
    context: TurnContext | None = None
    env: ToolEnv | None = None
    attempt: _Attempt | None = None
    image_sent: bool = False
    # The message's attachments (public dicts), their Agno images (LLM
    # copies) and whether this attempt's model was shown them.
    attachments: list[dict[str, Any]] = field(default_factory=list)
    attachment_images: list[Any] = field(default_factory=list)
    attachments_sent: bool = False
    # Phase 9: the chat's persona (app.services.personas.active.ActivePersona,
    # None when it could not be loaded) and the agent answering: "analyst"
    # or "research" (the router's choice).
    persona: Any = None
    agent: str = analyst.AGENT_NAME


_LIMIT_TEXT: Final[dict[str, str]] = {
    "tool_calls": (
        "The answer was ended: the model kept calling tools after the budget of {n} tool "
        "calls was used up."
    ),
    "model_requests": "The answer was ended after {m} model requests in one turn.",
    "deadline": "The answer was ended: it ran longer than {s:.0f} seconds.",
}


class ChatRunner:
    def __init__(self, deps: RunnerDeps) -> None:
        self.deps = deps

    # Public entry.

    async def run(self, turn: ActiveTurn, request: TurnRequest, emit: Emit) -> None:
        started = time.perf_counter()
        db = self.deps.session_factory()
        live = _Live(started=started)
        outcome = live.outcome
        message_id: str | None = None
        try:
            session = db.get(ChatSession, request.session_id)
            if session is None or session.user_id != request.user_id:
                await emit(sse.ERROR, {"code": sse.INVALID_REQUEST, "text": "chat not found"})
                return
            rows = persistence.start_turn(
                db,
                session,
                request.text,
                symbol=request.symbol,
                exchange=request.exchange,
                timeframe=request.timeframe,
                image_attached=request.image is not None or bool(request.attachment_ids),
            )
            message_id = turn.message_id = live.message_id = rows.message_id
            from app.agents import router

            # Teach mode keeps notes with the Analyst, which captures them as lessons.
            chosen = router.route(
                request.text,
                has_attachments=bool(request.attachment_ids),
                teach=_teach_mode(db, request.session_id),
            )
            if chosen is router.Route.SKILL_BUILDER:
                # Phase 8: "build skills from your recent learnings" goes to the Skill builder.
                outcome.agent = router.Route.SKILL_BUILDER.value
                await router.run_skill_builder_turn(
                    self.deps, db, turn, request, message_id, emit, outcome
                )
                return
            if chosen is router.Route.REFLECTION:
                # Phase 7: "reflect on what you learned" goes to the Reflection agent.
                outcome.agent = router.Route.REFLECTION.value
                await router.run_reflection_turn(
                    self.deps, db, turn, request, message_id, emit, outcome
                )
                return
            # Phase 9: the chat's persona shapes the Analyst or the Research
            # agent, and a clear research request goes to the Research agent.
            live.agent = (
                research.AGENT_NAME if chosen is router.Route.RESEARCH else analyst.AGENT_NAME
            )
            outcome.agent = live.agent
            live.persona = _active_persona(db, session)
            outcome.persona_id = live.persona.id if live.persona is not None else None
            if request.attachment_ids:
                failure = await self._claim_attachments(db, request, rows.user_message_id, live)
                if failure is not None:
                    await self._fail(db, message_id, outcome, emit, started, failure)
                    return
            outcome = await self._run_turn(db, turn, request, message_id, emit, live)
        except asyncio.CancelledError:
            # Our own stop backstop (or shutdown): keep what was produced.
            if message_id is not None:
                await self._finish_cancelled(db, message_id, live, emit)
        except Exception:
            logger.exception("Chat turn failed")
            outcome.status = "error"
            outcome.error = {"code": sse.INTERNAL_ERROR, "text": "The answer failed unexpectedly."}
            if message_id is not None:
                with contextlib.suppress(Exception):
                    db.rollback()
                    persistence.finish_turn(db, message_id, outcome)
            await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        finally:
            db.close()

    # The turn.

    async def _run_turn(
        self,
        db: Session,
        turn: ActiveTurn,
        request: TurnRequest,
        message_id: str,
        emit: Emit,
        live: _Live,
    ) -> persistence.TurnOutcome:
        started = live.started
        outcome = live.outcome
        registry = self.deps.llm_service.registry
        try:
            candidates = await registry.candidates()
            if not candidates:
                raise ProviderUnavailableError(NO_PROVIDER)
        except LLMError as exc:
            return await self._fail(db, message_id, outcome, emit, started, exc)

        context: TurnContext | None = None
        for index, provider in enumerate(candidates):
            has_next = index < len(candidates) - 1
            role = research.ROLE if live.agent == research.AGENT_NAME else analyst.ROLE
            try:
                bound = await registry.bind_or_refresh(provider, role)
            except LLMError as exc:
                return await self._fail(db, message_id, outcome, emit, started, exc)
            gate = discovery.vision_gate(db, bound.provider, bound.slug)
            live.bound = bound
            outcome.provider, outcome.slug = bound.provider, bound.slug
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    # Which agent answers: the chat names it ("Research") so
                    # the user sees why an answer has no drawings.
                    "agent": live.agent,
                    "model": {
                        "provider": bound.provider,
                        "slug": bound.slug,
                        "vision": gate.allowed,
                    },
                },
            )
            # The Research agent answers from market data across symbols: the
            # chart snapshot is not sent to it (and no image warning is due).
            researching = live.agent == research.AGENT_NAME
            image_sent = request.image is not None and gate.allowed and not researching
            live.attachments_sent = bool(request.attachment_ids) and gate.allowed
            if request.attachment_ids:
                await emit(
                    sse.ATTACHMENTS,
                    {"ids": list(request.attachment_ids), "sent_to_model": live.attachments_sent},
                )
            wants_image = not researching and (
                request.image is not None or request.image_requested or bool(request.attachment_ids)
            )
            if wants_image and not gate.allowed:
                warning = _no_vision_warning(gate, bound, request.attachment_ids)
                outcome.warnings.append(warning)
                await emit(sse.WARNING, warning)
            elif request.image_requested and request.image is None and not researching:
                # The browser held the image back believing the model blind
                # (a stale cached model, or capability unknown), but this
                # model can see: say so instead of answering without it.
                warning = {
                    "code": sse.IMAGE_NOT_ATTACHED,
                    "text": (
                        "The chart image was not sent because the browser thought the model "
                        "cannot see images. This model can: send again to include it."
                    ),
                }
                outcome.warnings.append(warning)
                await emit(sse.WARNING, warning)
            live.image_sent = image_sent
            if context is None:
                try:
                    context = await self._context(db, request, live)
                except Exception as exc:
                    return await self._fail(db, message_id, outcome, emit, started, exc)
                context.snapshot = {
                    "attached": request.image is not None,
                    "sent_to_model": image_sent,
                }
                live.context = context
            attempt, env = await self._attempt(
                db, turn, request, message_id, bound, context, gate, image_sent, emit, live
            )
            if attempt.auth_failed and has_next and not attempt.produced:
                warning = {
                    "code": sse.PROVIDER_FALLBACK,
                    "text": "The ChatGPT sign-in was refused; using the OpenAI API key instead.",
                }
                outcome.warnings.append(warning)
                await emit(sse.WARNING, warning)
                continue
            return await self._complete(
                db,
                message_id,
                outcome,
                emit,
                started,
                bound,
                context,
                env,
                attempt,
                image_sent,
                persona=live.persona,
            )
        return await self._fail(
            db, message_id, outcome, emit, started, ProviderUnavailableError(NO_PROVIDER)
        )

    async def _context(self, db: Session, request: TurnRequest, live: _Live) -> TurnContext:
        # Token budgets of the knowledge and skills sections: saved settings
        # (Settings, Agents tab), read per turn so a change applies at once.
        from app.services.agent_limits import load_agent_limits

        budgets = load_agent_limits(db)
        return await build_context(
            db,
            request.user_id,
            request.symbol,
            request.exchange,
            request.timeframe,
            annotations=self._annotation_service(),
            settings=self.deps.settings_service,
            ohlcv=self.deps.ohlcv,
            indicators=self._indicator_service(),
            clock=self.deps.clock,
            visible_range=request.visible_range,
            memory_store=self._memory_store(),
            task_text=request.text,
            knowledge_budget=budgets.knowledge_token_budget,
            skills_budget=budgets.skills_token_budget,
            # Phase 9: knowledge and skills scoped to another persona are left out.
            persona_id=live.persona.id if live.persona is not None else None,
            # The Research agent fetches the data it needs for each symbol.
            include_summaries=live.agent != research.AGENT_NAME,
        )

    def _memory_store(self) -> Any:
        """Approved memories (Agno's table in data/agno.db), or None without a data dir."""
        if self.deps.data_dir is None:
            return None
        from app.services.learning.memory_store import memory_store_for

        try:
            return memory_store_for(self.deps.data_dir)
        except Exception:
            logger.exception("The memory store could not be opened")
            return None

    def _attachment_service(self) -> Any:
        if self.deps.data_dir is None:
            return None
        from app.services.attachments import service_for_data_dir

        return service_for_data_dir(self.deps.data_dir, self.deps.clock)

    async def _claim_attachments(
        self, db: Session, request: TurnRequest, user_message_id: str, live: _Live
    ) -> Exception | None:
        """Attach the images to the stored user message and load their LLM copies.

        Returns the error to end the turn with, or None. The claim is one
        conditional UPDATE, so an image sent from two tabs at once goes
        with only one message.
        """
        from app.services.attachments.service import to_dict
        from app.services.attachments.validate import UploadError

        service = self._attachment_service()
        if service is None:
            return UploadError("image attachments are not available")
        ids = list(request.attachment_ids)
        if not service.claim(db, request.user_id, ids, user_message_id):
            return UploadError(
                "an attached image was already sent with another message or deleted; "
                "attach it again"
            )
        try:
            rows = [service.get_owned(db, request.user_id, i) for i in ids]
            live.attachments = [to_dict(r) for r in rows]
            live.attachment_images = await asyncio.to_thread(
                service.to_agno_images, db, request.user_id, ids
            )
        except (OSError, UploadError):
            logger.exception("Attachments of message %s could not be read", user_message_id)
            return UploadError("an attached image could not be read from storage")
        return None

    def _indicator_service(self) -> Any:
        from app.services.indicator_service import IndicatorService

        return IndicatorService(self.deps.ohlcv, self.deps.catalog, clock=self.deps.clock)

    def _annotation_service(self) -> Any:
        from app.services.chart.annotation_service import AnnotationService
        from app.services.chart.symbols import SymbolService

        return AnnotationService(
            self.deps.ohlcv,
            symbols=SymbolService(self.deps.gateway, clock=self.deps.clock),
            indicators=self._indicator_service(),
            clock=self.deps.clock,
            history_floor=self.deps.history_floor,
        )

    def _env(
        self,
        db: Session,
        turn: ActiveTurn,
        request: TurnRequest,
        message_id: str,
        run_id: str,
        bound: BoundModel,
        context: TurnContext,
        image_sent: bool,
        vision_note: str | None,
    ) -> ToolEnv:
        # Ids continue the session's numbering, so an id the model sees in
        # replayed history never names a result of this turn.
        store = ToolResultStore(
            persist=persistence.result_writer(db, message_id),
            start=persistence.last_result_number(db, request.session_id),
        )
        env = ToolEnv(
            db=db,
            user_id=request.user_id,
            session_id=request.session_id,
            message_id=message_id,
            run_id=run_id,
            symbol=context.symbol,
            exchange=context.exchange,
            timeframe=context.timeframe,
            ohlcv=self.deps.ohlcv,
            indicators=self._indicator_service(),
            annotations=self._annotation_service(),
            settings=self.deps.settings_service,
            store=store,
            model_provider=bound.provider,
            model_slug=bound.slug,
            market=self.deps.market,
            catalog=self.deps.catalog,
            image=request.image,
            vision_allowed=image_sent,
            vision_note=vision_note,
            limits=self.deps.limits,
            clock=self.deps.clock,
            chart_state_version=context.chart_state_version,
            stop=turn.stop,
        )
        env.save_block = persistence.block_writer(db, message_id)
        return env

    async def _attempt(
        self,
        db: Session,
        turn: ActiveTurn,
        request: TurnRequest,
        message_id: str,
        bound: BoundModel,
        context: TurnContext,
        gate: discovery.VisionGate,
        image_sent: bool,
        emit: Emit,
        live: _Live,
    ) -> tuple[_Attempt, ToolEnv]:
        run_id = str(uuid.uuid4())
        turn.run_id = run_id
        env = self._env(
            db, turn, request, message_id, run_id, bound, context, image_sent, gate.warning
        )
        env.attachment_ids = list(request.attachment_ids)
        env.resend_of = request.resend_of
        env.attachments_sent = live.attachments_sent
        env.attachment_service = self._attachment_service()
        attempt = _Attempt()
        live.env, live.attempt = env, attempt
        persona_parts = list(live.persona.instructions) if live.persona is not None else []
        if live.agent == research.AGENT_NAME:
            from app.agents.tools.research_tools import build_research_tools

            agent = research.build_agent(
                model=bound.model,
                tools=build_research_tools(env),
                context_text=context.to_text() + context.applied_text(),
                session_id=request.session_id,
                db=analyst.agno_db(self.deps.data_dir) if self.deps.data_dir else None,
                tool_call_limit=self.deps.limits.max_tool_calls,
                persona=persona_parts,
            )
            await self._run_agent(agent, request, run_id, None, env, turn, attempt, emit, bound)
            return attempt, env
        teach = _teach_mode(db, request.session_id)
        images: list[Any] = []
        if image_sent and request.image is not None:
            from agno.media import Image

            images.append(Image(content=request.image.content, mime_type=request.image.mime_type))
        if live.attachments_sent:
            images.extend(live.attachment_images)
        skills, example_images, examples_sent = _turn_skills(
            db,
            request,
            context,
            env,
            gate.allowed,
            len(images),
            persona_id=live.persona.id if live.persona is not None else None,
        )
        images.extend(example_images)
        agent = analyst.build_agent(
            model=bound.model,
            tools=build_tools(env),
            context_text=context.to_text()
            + context.applied_text()
            + context.skills_text(examples_sent)
            + attachments_context(live.attachments, sent_to_model=live.attachments_sent)
            + (_lessons_context(db, request) if teach else ""),
            session_id=request.session_id,
            db=analyst.agno_db(self.deps.data_dir) if self.deps.data_dir else None,
            tool_call_limit=self.deps.limits.max_tool_calls,
            teach_mode=teach,
            skills=skills,
            persona=persona_parts,
            answer_style=_answer_style(db),
        )
        await self._run_agent(
            agent, request, run_id, images or None, env, turn, attempt, emit, bound
        )
        return attempt, env

    async def _run_agent(
        self,
        agent: Any,
        request: TurnRequest,
        run_id: str,
        images: list[Any] | None,
        env: ToolEnv,
        turn: ActiveTurn,
        attempt: _Attempt,
        emit: Emit,
        bound: BoundModel,
    ) -> None:
        """Stream one agent run and map a failure onto the attempt (auth refusals included)."""
        try:
            await self._stream(agent, request, run_id, images, env, turn, attempt, emit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt.auth_failed = is_auth_error(exc, bound.auth_statuses) or bound.auth_failed
            attempt.error = _error_for(exc, bound)
        else:
            if attempt.error is not None:
                # Agno reports a failed streamed request as a run error event
                # with a bare message; the response tap knows the status and
                # the plan error code behind it.
                attempt.auth_failed = bound.auth_failed
                attempt.error = _error_for(_RunFailedError(attempt.error["text"]), bound)
            elif not attempt.produced and _stream_failed(bound):
                # A response.failed event ends the stream without an exception;
                # the tap read its code, so the user is told instead of getting
                # an empty answer.
                attempt.error = _error_for(_RunFailedError(""), bound)

    async def _stream(
        self,
        agent: Any,
        request: TurnRequest,
        run_id: str,
        images: list[Any] | None,
        env: ToolEnv,
        turn: ActiveTurn,
        attempt: _Attempt,
        emit: Emit,
    ) -> None:
        limits = env.limits
        stream = agent.arun(
            request.text or (IMAGES_ONLY_TEXT if request.attachment_ids else ""),
            stream=True,
            stream_events=True,
            session_id=request.session_id,
            user_id=analyst.AGNO_USER_ID,
            run_id=run_id,
            images=images,
        )
        try:
            async with asyncio.timeout(limits.max_turn_seconds):
                await self._consume(stream, run_id, env, turn, attempt, emit)
        except TimeoutError:
            attempt.limited = "deadline"
            await _cancel_run(run_id)
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    await closer()

    async def _consume(
        self,
        stream: Any,
        run_id: str,
        env: ToolEnv,
        turn: ActiveTurn,
        attempt: _Attempt,
        emit: Emit,
    ) -> None:
        from agno.run.agent import RunEvent

        limits = env.limits
        async for event in stream:
            if turn.stop.is_set():
                attempt.stopped = True
                break
            kind = getattr(event, "event", None)
            if kind == RunEvent.run_content.value:
                content = getattr(event, "content", None)
                if isinstance(content, str) and content:
                    attempt.produced = True
                    attempt.text.append(content)
                    await emit(sse.DELTA, {"text": content})
            elif kind == RunEvent.model_request_started.value:
                attempt.model_requests += 1
                if attempt.model_requests > limits.max_model_requests:
                    attempt.limited = "model_requests"
                    await _cancel_run(run_id)
                    break
            elif kind == RunEvent.tool_call_started.value:
                attempt.tool_calls_seen += 1
                if attempt.tool_calls_seen > limits.max_tool_calls + limits.tool_call_grace:
                    # The budget is spent and the model keeps asking:
                    # every refused batch would cost one more request.
                    attempt.limited = "tool_calls"
                    await _cancel_run(run_id)
                    break
                attempt.produced = True
                if attempt.needs_break():
                    # A new model iteration: keep its text off the end of
                    # the previous one (Agno joins them without a break).
                    attempt.text.append(ITERATION_BREAK)
                    await emit(sse.DELTA, {"text": ITERATION_BREAK})
                tool = event.tool
                await emit(
                    sse.TOOL_START,
                    {
                        "call_id": tool.tool_call_id,
                        "name": tool.tool_name,
                        "args_summary": args_summary(tool.tool_args),
                    },
                )
            elif kind in (RunEvent.tool_call_completed.value, RunEvent.tool_call_error.value):
                await self._tool_end(event, env, attempt, emit)
            elif kind == RunEvent.run_completed.value:
                attempt.usage = usage_of(getattr(event, "metrics", None))
                final = getattr(event, "content", None)
                attempt.final_text = final if isinstance(final, str) else None
            elif kind == RunEvent.run_error.value:
                attempt.error = {
                    "code": sse.MODEL_ERROR,
                    "text": safe_message(getattr(event, "content", None) or "The model failed."),
                }
            elif kind == RunEvent.run_cancelled.value:
                attempt.stopped = True

    async def _tool_end(self, event: Any, env: ToolEnv, attempt: _Attempt, emit: Emit) -> None:
        tool = event.tool
        parsed = parse_tool_result(getattr(tool, "result", None) or getattr(event, "error", None))
        if getattr(tool, "tool_call_error", False):
            parsed["ok"] = False
        record = {
            "call_id": tool.tool_call_id,
            "name": tool.tool_name,
            "args": json_safe(tool.tool_args or {}),
            **parsed,
        }
        attempt.tool_calls.append(record)
        await emit(
            sse.TOOL_END,
            {
                "call_id": record["call_id"],
                "name": record["name"],
                "ok": record["ok"],
                "result_id": record["result_id"],
                "summary": record["summary"],
            },
        )
        for name, data in env.take_events():
            await emit(name, data)

    # Endings.

    async def _complete(
        self,
        db: Session,
        message_id: str,
        outcome: persistence.TurnOutcome,
        emit: Emit,
        started: float,
        bound: BoundModel,
        context: TurnContext,
        env: ToolEnv,
        attempt: _Attempt,
        image_sent: bool,
        *,
        persona: Any = None,
    ) -> persistence.TurnOutcome:
        # Events of a tool whose tool_end never came (a stop mid-call).
        for name, data in env.take_events():
            await emit(name, data)
        _fill_outcome(
            outcome,
            bound,
            context,
            env,
            attempt,
            image_sent,
            started,
            persona=persona,
            live_agent=outcome.agent or analyst.AGENT_NAME,
        )
        if attempt.error is not None and not attempt.stopped and attempt.limited is None:
            outcome.status = "error"
            outcome.error = attempt.error
        else:
            outcome.status = "stopped" if attempt.stopped or attempt.limited else "complete"
        warning = _limit_warning(env, attempt)
        if warning is not None:
            outcome.warnings.append(warning)
            await emit(sse.WARNING, warning)
        persistence.finish_turn(db, message_id, outcome)
        _record_use(db, message_id, bound, attempt)
        created = await _capture_lessons(db, message_id, emit)
        _record_metrics(
            db, message_id, len(env.annotations_created), created, persona_id=outcome.persona_id
        )
        if outcome.status == "error":
            await emit(sse.ERROR, {**(outcome.error or {}), "message_id": message_id})
        else:
            await emit(sse.DONE, self._done(message_id, outcome))
        return outcome

    async def _finish_cancelled(
        self, db: Session, message_id: str, live: _Live, emit: Emit
    ) -> None:
        """Store a cancelled turn with everything it produced, then emit ``done``.

        The cancel can land anywhere (inside a tool, between deltas), so the
        session is rolled back first and every step is guarded: a failure
        here must not hide the partial answer that was already streamed.
        """
        with contextlib.suppress(Exception):
            db.rollback()
        outcome = live.outcome
        env, attempt = live.env, live.attempt
        if env is not None:
            # Side events of tools that finished (or were cut) before the cancel.
            for name, data in env.take_events():
                with contextlib.suppress(Exception):
                    await emit(name, data)
        if (
            live.bound is not None
            and live.context is not None
            and env is not None
            and attempt is not None
        ):
            try:
                _fill_outcome(
                    outcome,
                    live.bound,
                    live.context,
                    env,
                    attempt,
                    live.image_sent,
                    live.started,
                    persona=live.persona,
                    live_agent=live.agent,
                )
            except Exception:
                logger.exception("The stopped turn's trace could not be assembled")
        outcome.status = "stopped"
        outcome.latency_ms = _ms(live.started)
        try:
            persistence.finish_turn(db, message_id, outcome)
        except Exception:
            logger.exception("The stopped turn could not be stored")
            with contextlib.suppress(Exception):
                db.rollback()
        if live.bound is not None and attempt is not None:
            with contextlib.suppress(Exception):
                _record_use(db, message_id, live.bound, attempt)
        created = await _capture_lessons(db, message_id, emit)
        _record_metrics(
            db,
            message_id,
            len(env.annotations_created) if env else 0,
            created,
            persona_id=outcome.persona_id,
        )
        await emit(sse.DONE, self._done(message_id, outcome))

    async def _fail(
        self,
        db: Session,
        message_id: str,
        outcome: persistence.TurnOutcome,
        emit: Emit,
        started: float,
        exc: BaseException,
    ) -> persistence.TurnOutcome:
        outcome.status = "error"
        outcome.error = _error_for(exc, None)
        outcome.latency_ms = _ms(started)
        db.rollback()
        persistence.finish_turn(db, message_id, outcome)
        # The user's explanation and images still belong to their lesson
        # when the model could not answer.
        created = await _capture_lessons(db, message_id, emit)
        _record_metrics(db, message_id, 0, created, persona_id=outcome.persona_id)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome

    @staticmethod
    def _done(message_id: str, outcome: persistence.TurnOutcome) -> dict[str, Any]:
        # ``confidence`` is the server's parsed value: the browser shows the
        # chip from it, so what the user sees matches what is stored.
        return {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
            "confidence": outcome.confidence,
            "agent": outcome.agent,
        }


def _fill_outcome(
    outcome: persistence.TurnOutcome,
    bound: BoundModel,
    context: TurnContext,
    env: ToolEnv,
    attempt: _Attempt,
    image_sent: bool,
    started: float,
    *,
    persona: Any = None,
    live_agent: str = analyst.AGENT_NAME,
) -> None:
    """The answer's content and full trace from what the turn produced so far."""
    text = attempt.content
    # Only data results of this answer can verify a fact (tool_kinds.py).
    parsed = brief.parse_brief(text, set(env.store.evidence_ids()))
    outcome.content = text
    outcome.facts = parsed.facts if parsed.structured else []
    outcome.interpretation = parsed.interpretation
    outcome.confidence = parsed.confidence
    applied = env.skills.applied(context.applied) if env.skills is not None else context.applied
    outcome.applied = cite_applied(applied, parsed.applied, text)
    outcome.annotations = {
        "created": list(env.annotations_created),
        "rejected": list(env.annotations_rejected),
    }
    outcome.tool_calls = list(attempt.tool_calls)
    outcome.provider, outcome.slug = bound.provider, bound.slug
    outcome.run_id = env.run_id
    outcome.timeframe = context.timeframe
    outcome.chart_state_version = context.chart_state_version
    outcome.context_trace = context.trace()
    outcome.agent = live_agent
    if persona is not None:
        # Which persona shaped this answer (also in chat_messages.persona_id).
        outcome.persona_id = persona.id
        outcome.context_trace["persona"] = persona.trace()
    if live_agent == research.AGENT_NAME:
        outcome.context_trace["route"] = research.AGENT_NAME
    if env.skills is not None and (env.skills.followed or env.skills.example_images):
        # Which skill was followed and the parameters each tool call took from it.
        outcome.context_trace["skills"] = env.skills.trace()
    if env.attachment_ids:
        # Which images produced this answer, and whether the model saw them.
        outcome.context_trace["attachments"] = {
            "ids": list(env.attachment_ids),
            "sent_to_model": env.attachments_sent,
        }
    if env.resend_of:
        # This answer re-sends the images of an earlier answer that could not see them.
        outcome.context_trace["resend_of"] = env.resend_of
    outcome.image_sent = image_sent or env.attachments_sent
    outcome.usage = attempt.usage
    outcome.latency_ms = _ms(started)


def _limit_warning(env: ToolEnv, attempt: _Attempt) -> dict[str, Any] | None:
    limits = env.limits
    if attempt.limited is not None:
        text = _LIMIT_TEXT[attempt.limited].format(
            n=limits.max_tool_calls, m=limits.max_model_requests, s=limits.max_turn_seconds
        )
        return {"code": sse.TOOL_LIMIT, "text": text, "reason": attempt.limited}
    if env.calls_made >= limits.max_tool_calls:
        return {
            "code": sse.TOOL_LIMIT,
            "text": f"The answer used all {limits.max_tool_calls} tool calls of a turn.",
        }
    return None


def _record_use(db: Session, message_id: str, bound: BoundModel, attempt: _Attempt) -> None:
    """One model_uses row for an attempt that produced anything or reported usage."""
    if not (attempt.produced or attempt.usage):
        return
    try:
        record_model_use(db, OUTPUT_KIND, message_id, bound.provider, bound.slug, attempt.usage)
    except ValueError:
        logger.warning("Model use for message %s could not be recorded", message_id)


def _no_vision_warning(
    gate: discovery.VisionGate, bound: BoundModel, attachment_ids: list[str]
) -> dict[str, Any]:
    """The no_vision warning: what was not sent, and a one-click switch when possible."""
    text = gate.warning or "The chosen model is not known to accept images."
    warning: dict[str, Any] = {"code": sse.NO_VISION, "text": text, "suggestion": gate.suggestion}
    if attachment_ids:
        warning["attachment_ids"] = list(attachment_ids)
        warning["text"] = (
            f"{text} Your {len(attachment_ids)} attached image(s) are kept with the message: "
            "switch to a model with vision and send again to include them."
        )
    if gate.suggestion:
        # The browser posts this body as JSON to switch the analyst's model.
        warning["switch"] = {
            "url": "/settings/models/override",
            "method": "POST",
            "body": {"role": analyst.ROLE, "provider": bound.provider, "slug": gate.suggestion},
        }
    return warning


def _turn_skills(
    db: Session,
    request: TurnRequest,
    context: TurnContext,
    env: ToolEnv,
    vision: bool,
    images_in_turn: int,
    *,
    persona_id: str | None = None,
) -> tuple[Any, list[Any], list[dict[str, Any]]]:
    """(Agno SafeSkills or None, example images, examples sent) for this attempt.

    The approved skills come from the database (app/services/skills/
    loader.py); following one (get_skill_instructions) gives the analysis
    tools its parameters through ``env.skills`` for this turn only. A
    failure here costs the turn its skills, never the answer.

    ``persona_id`` must be the same persona the context used to list the
    skills: otherwise a skill scoped to the chat's persona is listed in the
    context but filtered out of Agno, so it can never be followed.
    """
    from app.services.skills import apply, loader

    state = apply.TurnSkills(context.skills)
    env.skills = state
    try:
        # Only the skills the context listed (their triggers match this chart and task).
        listed = [item["id"] for item in context.skills.items] if context.skills is not None else []
        skills = loader.build_turn_skills(
            db, persona=persona_id, on_follow=state.follow, only=listed
        )
        images, sent = apply.example_images(
            db,
            context.skills,
            user_id=request.user_id,
            attachment_service=env.attachment_service,
            vision=vision,
            images_in_turn=images_in_turn,
        )
    except Exception:
        logger.exception("Skills could not be loaded for this turn")
        with contextlib.suppress(Exception):
            db.rollback()
        return None, [], []
    state.example_images = [
        {"label": item["label"], "attachment_id": item["attachment_id"]} for item in sent
    ]
    return skills, images, sent


def _active_persona(db: Session, session: ChatSession) -> Any:
    """The chat's persona for this turn, or None: a failure costs the persona, never the turn."""
    from app.services.personas.active import active_for_session

    try:
        return active_for_session(db, session)
    except Exception:
        logger.exception("The persona of chat %s could not be loaded", session.id)
        with contextlib.suppress(Exception):
            db.rollback()
        return None


def _teach_mode(db: Session, session_id: str) -> bool:
    """Whether the chat is in Teach mode (a per-session toggle)."""
    session = db.get(ChatSession, session_id)
    return bool(getattr(session, "teach_mode", False)) if session is not None else False


def _answer_style(db: Session) -> str | None:
    """The saved Answer style (Settings, General); None when it cannot be read."""
    from app.services.settings_service import SettingsService

    try:
        return str(SettingsService().get(db, "answer_style"))
    except Exception:
        logger.warning("The answer style could not be read; using the default brief")
        return None


def _lessons_context(db: Session, request: TurnRequest) -> str:
    """This chat's open lessons (ids and titles) for Teach mode notes; "" on any failure."""
    from app.services.lessons import capture

    try:
        return capture.chat_lessons_context(db, request.user_id, request.session_id)
    except Exception:
        logger.exception("Lessons of chat %s could not be listed", request.session_id)
        return ""


async def _capture_lessons(db: Session, message_id: str, emit: Emit) -> int:
    """Link the turn's user message, images and readings to lessons; emit ``lesson``.

    Capture is a by-product of the turn: a failure is logged and never
    changes how the turn ends. Returns how many lessons it created.
    """
    from app.services.lessons import capture

    try:
        results = capture.on_turn_complete(db, message_id)
    except Exception:
        logger.exception("Lesson capture failed for message %s", message_id)
        with contextlib.suppress(Exception):
            db.rollback()
        return 0
    for result in results:
        with contextlib.suppress(Exception):
            await emit(sse.LESSON, result.event())
    return sum(1 for result in results if getattr(result, "created", False))


def _record_metrics(
    db: Session,
    message_id: str,
    proposed: int,
    lessons_created: int,
    *,
    persona_id: str | None = None,
) -> None:
    """The turn's review counters (turn_metrics); a failure never changes the turn.

    ``persona_id`` (Phase 9) is copied onto the row so the Learning
    dashboard can filter by persona without joining the messages.
    """
    from app.services.learning import metrics

    try:
        row = metrics.record_turn(
            db, message_id, proposed=proposed, lessons_created=lessons_created
        )
        if persona_id and row.persona_id != persona_id:
            row.persona_id = persona_id
            db.commit()
    except Exception:
        logger.exception("Turn metrics could not be recorded for message %s", message_id)
        with contextlib.suppress(Exception):
            db.rollback()


_LABEL_RE: Final = re.compile(r"\[([BMS])(\d{1,3})\]", re.IGNORECASE)
_VERSION_RE: Final = re.compile(r"\bv(\d{1,4})\b", re.IGNORECASE)
_QUOTED_RE: Final = re.compile(r"[\'\"\u2018\u201c](.+)[\'\"\u2019\u201d]")
_ELLIPSIS: Final = ("...", "\u2026")
_KIND_WORDS: Final[dict[str, str]] = {
    "best_practices": "best practice",
    "memories": "memory",
    "skills": "skill",
}
# Kinds whose citation must name the version that was applied.
_VERSIONED: Final = frozenset({"best_practices", "skills"})
# A truncated citation must still name this much of the title to count.
_MIN_PREFIX: Final = 20


@dataclass(frozen=True, slots=True)
class _Citation:
    """One bullet of the brief's Applied list, parsed."""

    kind: str | None
    labels: frozenset[str]
    title: str | None
    version: int | None


def _norm_title(text: str) -> str:
    cleaned = " ".join(text.lower().split())
    for mark in _ELLIPSIS:
        cleaned = cleaned.removesuffix(mark)
    return cleaned.strip(" .,;:")


def _parse_citation(line: str) -> _Citation:
    text = " ".join(str(line).split())
    # "Applied: Skill 'Weekly balance zones' v3" names the same item as the bare bullet.
    if text.lower().startswith("applied:"):
        text = text[len("applied:") :].lstrip()
    lowered = text.lower()
    kind = next((key for key, word in _KIND_WORDS.items() if lowered.startswith(word)), None)
    labels = frozenset(f"[{m.group(1).upper()}{int(m.group(2))}]" for m in _LABEL_RE.finditer(text))
    quoted = _QUOTED_RE.search(text)
    version = _VERSION_RE.search(text[quoted.end() :] if quoted else text)
    return _Citation(
        kind=kind,
        labels=labels,
        title=_norm_title(quoted.group(1)) if quoted else None,
        version=int(version.group(1)) if version else None,
    )


def _title_matches(cited: str, title: str) -> bool:
    """Exact title, or a fair prefix when either side was cut short with '...'."""
    own = _norm_title(title)
    if not own or not cited:
        return False
    if cited == own:
        return True
    title_cut = str(title).rstrip().endswith(_ELLIPSIS)
    if title_cut and cited.startswith(own):
        return True
    # "Always uses the 20 and 50 period EMA ... trend direction": the part
    # before the first ellipsis must be a fair prefix of the title.
    prefix = cited
    for mark in _ELLIPSIS:
        prefix = prefix.split(mark, 1)[0]
    prefix = prefix.strip(" .,;:")
    return len(prefix) >= _MIN_PREFIX and own.startswith(prefix)


def _is_cited(key: str, item: Mapping[str, Any], citations: list[_Citation]) -> bool:
    label = str(item.get("label") or "").upper()
    version = item.get("version")
    for citation in citations:
        if label and label in citation.labels:
            matched = True
        else:
            matched = (
                citation.kind == key
                and citation.title is not None
                and (
                    _title_matches(citation.title, str(item.get("title") or ""))
                    # A skill is listed with its skill_name too, and the model
                    # may cite it by that slug: "Skill 'weekly-balance-zones' v3".
                    or (key == "skills" and citation.title == str(item.get("name") or ""))
                )
            )
        if not matched:
            continue
        # A best practice or skill cited at another version is not what was applied.
        if key in _VERSIONED and citation.version is not None and citation.version != version:
            continue
        return True
    return False


def _inline_citation(content: str | None) -> _Citation | None:
    """The [Bn], [Mn] and [Sn] labels used inline in an answer, as one citation."""
    if not content:
        return None
    labels = frozenset(
        f"[{m.group(1).upper()}{int(m.group(2))}]" for m in _LABEL_RE.finditer(content)
    )
    return _Citation(kind=None, labels=labels, title=None, version=None) if labels else None


def cite_applied(
    applied: Mapping[str, Any] | None, cited: list[str], content: str | None = None
) -> dict[str, Any]:
    """The applied record with ``cited`` per item: did the brief's Applied list name it?

    Each Applied bullet is parsed into its kind, labels ([B1], [M1], [S1]),
    quoted title and version. An item is cited when a bullet carries its
    label, or names its kind and exact title (a memory title cut with '...'
    matches the full text); a best practice or skill cited at another
    version does not count.
    An answer with no Applied list (a short recall or plain answer) cites
    inline instead: then a label of the item anywhere in ``content`` counts.
    An answer that has an Applied list is judged by that list only, so a
    label in passing does not mark an item it did not follow.
    An empty record keeps its earlier shape.
    """
    out: dict[str, Any] = dict(applied or {})
    citations = [_parse_citation(c) for c in cited]
    if not citations:
        inline = _inline_citation(content)
        if inline is not None:
            citations.append(inline)
    for key in ("memories", "best_practices", "skills"):
        items = out.get(key)
        if not items:
            continue
        out[key] = [{**item, "cited": _is_cited(key, item, citations)} for item in items]
    return out


async def _cancel_run(run_id: str) -> None:
    """Ask Agno to cancel a run; a failure only means it already ended."""
    from agno.agent import Agent

    with contextlib.suppress(Exception):
        await Agent.acancel_run(run_id)


class _RunFailedError(Exception):
    """A run error event, as an exception for the shared error mapping."""


def _stream_failed(bound: BoundModel) -> bool:
    """True when the model's tap recorded an error event inside a 200 stream."""
    wiring = getattr(bound.model, "copilot_wiring", None)
    tap = getattr(wiring, "tap", None)
    return bool(tap is not None and tap.last_status is None and tap.last_error_code)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _error_for(exc: BaseException, bound: BoundModel | None) -> dict[str, str]:
    """An SSE error payload for a failed turn; never carries a credential."""
    from app.services.chart.errors import ChartError

    if isinstance(exc, ProviderUnavailableError):
        code = sse.NOT_SIGNED_IN if str(exc) == NO_PROVIDER else sse.NO_MODELS
        text = (
            "Not signed in: sign in with ChatGPT (or add an OpenAI API key) on the Settings "
            "page, then ask again."
            if code == sse.NOT_SIGNED_IN
            else safe_message(exc)
        )
        return {"code": code, "text": text}
    if isinstance(exc, CredentialUnavailableError):
        return {"code": sse.CREDENTIAL_UNAVAILABLE, "text": safe_message(exc)}
    if isinstance(exc, ChartError):
        return {"code": sse.INVALID_REQUEST, "text": safe_message(exc.message)}
    from app.services.attachments.validate import UploadError

    if isinstance(exc, UploadError):
        return {"code": sse.INVALID_REQUEST, "text": safe_message(exc.message)}
    detail = safe_message(exc) if str(exc) else ""
    wiring = getattr(bound.model, "copilot_wiring", None) if bound is not None else None
    tap = getattr(wiring, "tap", None)
    if bound is not None and bound.auth_failed:
        return {
            "code": sse.NOT_SIGNED_IN,
            "text": bound.failure_sentence()
            or "The model provider refused the sign-in. Sign in again.",
        }
    # The plan's usage limit may reach us as bare upstream text only (an
    # error event inside a 200 stream that no tap saw): its code is implied.
    text_code = code_from_text(str(exc))
    if (tap is not None and tap.has_error) or text_code is not None:
        # The response tap knows the status, the plan error code and the
        # reset time that Agno's bare run error message leaves out.
        code = (tap.last_error_code if tap is not None else None) or text_code
        retry_at = tap.last_retry_at if tap is not None else None
        plan = wiring.policy.plan_errors if wiring is not None else True
        status = tap.last_status if tap is not None else None
        text = explain_failure(status, code, detail or None, plan=plan, retry_at=retry_at)
        is_plan = plan_error_sentence(code) is not None
        error = {"code": sse.PLAN_ERROR if is_plan else sse.MODEL_ERROR, "text": text}
        if is_limit_code(code):
            # One click to the key form; the key is never used without the user.
            error["action_href"] = API_KEY_ACTION["href"]
            error["action_label"] = API_KEY_ACTION["label"]
            if retry_at is not None:
                error["retry_at"] = retry_at.isoformat()
        return error
    if isinstance(exc, PlanRequestError):
        return {"code": sse.PLAN_ERROR, "text": detail or "The ChatGPT plan refused the request."}
    return {"code": sse.MODEL_ERROR, "text": safe_message(exc) or "The model request failed."}
