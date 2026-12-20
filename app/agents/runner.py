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
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy.orm import Session, sessionmaker

from app.agents import analyst, brief, persistence, sse
from app.agents.context import TurnContext, build_context
from app.agents.env import AttachedImage, ToolEnv, TurnLimits
from app.agents.results import ToolResultStore, json_safe
from app.agents.tools import build_tools
from app.db.models import ChatSession
from app.services.llm import discovery
from app.services.llm.errors import (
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
    # model itself and says so with a no_vision warning, so an image is never
    # dropped silently.
    image_requested: bool = False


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

    @property
    def content(self) -> str:
        joined = "".join(self.text)
        return joined if joined.strip() else (self.final_text or "")


class ChatRunner:
    def __init__(self, deps: RunnerDeps) -> None:
        self.deps = deps

    # Public entry.

    async def run(self, turn: ActiveTurn, request: TurnRequest, emit: Emit) -> None:
        started = time.perf_counter()
        db = self.deps.session_factory()
        outcome = persistence.TurnOutcome(status="error")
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
                image_attached=request.image is not None,
            )
            message_id = turn.message_id = rows.message_id
            outcome = await self._run_turn(db, turn, request, message_id, emit, started)
        except asyncio.CancelledError:
            # Our own stop backstop (or shutdown): keep what was produced.
            outcome.status = "stopped"
            outcome.latency_ms = _ms(started)
            if message_id is not None:
                with contextlib.suppress(Exception):
                    db.rollback()
                    persistence.finish_turn(db, message_id, outcome)
                await emit(sse.DONE, self._done(message_id, outcome))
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
        started: float,
    ) -> persistence.TurnOutcome:
        outcome = persistence.TurnOutcome(status="error")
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
            try:
                bound = await registry.bind_or_refresh(provider, analyst.ROLE)
            except LLMError as exc:
                return await self._fail(db, message_id, outcome, emit, started, exc)
            gate = discovery.vision_gate(db, bound.provider, bound.slug)
            outcome.provider, outcome.slug = bound.provider, bound.slug
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    "model": {
                        "provider": bound.provider,
                        "slug": bound.slug,
                        "vision": gate.allowed,
                    },
                },
            )
            image_sent = request.image is not None and gate.allowed
            wants_image = request.image is not None or request.image_requested
            if wants_image and not gate.allowed:
                warning = {
                    "code": sse.NO_VISION,
                    "text": gate.warning or "The chosen model is not known to accept images.",
                    "suggestion": gate.suggestion,
                }
                outcome.warnings.append(warning)
                await emit(sse.WARNING, warning)
            if context is None:
                try:
                    context = await self._context(db, request)
                except Exception as exc:
                    return await self._fail(db, message_id, outcome, emit, started, exc)
                context.snapshot = {
                    "attached": request.image is not None,
                    "sent_to_model": image_sent,
                }
            attempt, env = await self._attempt(
                db, turn, request, message_id, bound, context, gate, image_sent, emit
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
                db, message_id, outcome, emit, started, bound, context, env, attempt, image_sent
            )
        return await self._fail(
            db, message_id, outcome, emit, started, ProviderUnavailableError(NO_PROVIDER)
        )

    async def _context(self, db: Session, request: TurnRequest) -> TurnContext:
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
        )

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
        store = ToolResultStore(persist=persistence.result_writer(db, message_id))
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
    ) -> tuple[_Attempt, ToolEnv]:
        run_id = str(uuid.uuid4())
        turn.run_id = run_id
        env = self._env(
            db, turn, request, message_id, run_id, bound, context, image_sent, gate.warning
        )
        agent = analyst.build_agent(
            model=bound.model,
            tools=build_tools(env),
            context_text=context.to_text(),
            session_id=request.session_id,
            db=analyst.agno_db(self.deps.data_dir) if self.deps.data_dir else None,
            tool_call_limit=self.deps.limits.max_tool_calls,
        )
        images = None
        if image_sent and request.image is not None:
            from agno.media import Image

            images = [Image(content=request.image.content, mime_type=request.image.mime_type)]
        attempt = _Attempt()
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
        return attempt, env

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
        from agno.run.agent import RunEvent

        stream = agent.arun(
            request.text,
            stream=True,
            stream_events=True,
            session_id=request.session_id,
            user_id=analyst.AGNO_USER_ID,
            run_id=run_id,
            images=images,
        )
        try:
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
                elif kind == RunEvent.tool_call_started.value:
                    attempt.produced = True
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
                        "text": safe_message(
                            getattr(event, "content", None) or "The model failed."
                        ),
                    }
                elif kind == RunEvent.run_cancelled.value:
                    attempt.stopped = True
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    await closer()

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
    ) -> persistence.TurnOutcome:
        # Events of a tool whose tool_end never came (a stop mid-call).
        for name, data in env.take_events():
            await emit(name, data)
        text = attempt.content
        known = {r.result_id for r in env.store.all() if r.ok}
        parsed = brief.parse_brief(text, known)
        outcome.content = text
        outcome.facts = parsed.facts if parsed.structured else []
        outcome.interpretation = parsed.interpretation
        outcome.confidence = parsed.confidence
        outcome.applied = context.applied
        outcome.annotations = {
            "created": list(env.annotations_created),
            "rejected": list(env.annotations_rejected),
        }
        outcome.tool_calls = attempt.tool_calls
        outcome.run_id = env.run_id
        outcome.timeframe = context.timeframe
        outcome.chart_state_version = context.chart_state_version
        outcome.image_sent = image_sent
        outcome.usage = attempt.usage
        outcome.latency_ms = _ms(started)
        if attempt.error is not None and not attempt.stopped:
            outcome.status = "error"
            outcome.error = attempt.error
        else:
            outcome.status = "stopped" if attempt.stopped else "complete"
        if env.calls_made >= env.limits.max_tool_calls:
            warning = {
                "code": sse.TOOL_LIMIT,
                "text": f"The answer used all {env.limits.max_tool_calls} tool calls of a turn.",
            }
            outcome.warnings.append(warning)
            await emit(sse.WARNING, warning)
        persistence.finish_turn(db, message_id, outcome)
        if attempt.produced or attempt.usage:
            try:
                record_model_use(
                    db, OUTPUT_KIND, message_id, bound.provider, bound.slug, attempt.usage
                )
            except ValueError:
                logger.warning("Model use for message %s could not be recorded", message_id)
        if outcome.status == "error":
            await emit(sse.ERROR, {**(outcome.error or {}), "message_id": message_id})
        else:
            await emit(sse.DONE, self._done(message_id, outcome))
        return outcome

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
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome

    @staticmethod
    def _done(message_id: str, outcome: persistence.TurnOutcome) -> dict[str, Any]:
        return {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
        }


class _RunFailedError(Exception):
    """A run error event, as an exception for the shared error mapping."""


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
    detail = safe_message(exc) if str(exc) else ""
    wiring = getattr(bound.model, "copilot_wiring", None) if bound is not None else None
    tap = getattr(wiring, "tap", None)
    if bound is not None and bound.auth_failed:
        return {
            "code": sse.NOT_SIGNED_IN,
            "text": bound.failure_sentence()
            or "The model provider refused the sign-in. Sign in again.",
        }
    if tap is not None and tap.last_status is not None:
        # The response tap knows the status and the plan error code that
        # Agno's bare run error message leaves out.
        code = tap.last_error_code
        text = explain_failure(
            tap.last_status, code, detail or None, plan=wiring.policy.plan_errors
        )
        is_plan = plan_error_sentence(code) is not None
        return {"code": sse.PLAN_ERROR if is_plan else sse.MODEL_ERROR, "text": text}
    if isinstance(exc, PlanRequestError):
        return {"code": sse.PLAN_ERROR, "text": detail or "The ChatGPT plan refused the request."}
    return {"code": sse.MODEL_ERROR, "text": safe_message(exc) or "The model request failed."}
