"""The per-turn environment the tools run in, and how tools are bound to it.

A tool is written as ``async def name(env: ToolEnv, ...) -> ToolOutput`` with
a docstring and type hints; :func:`bind_tool` turns it into the function Agno
sees: same name, same documented parameters minus ``env``, returning the
JSON string the model reads. Binding per turn (instead of reaching for
globals or Agno's ``run_context.dependencies``) keeps every tool testable
with a hand-made env and keeps one turn's database session, user and
result store out of every other turn's reach.

Every call goes through :meth:`ToolEnv.invoke`, which

* serialises tool bodies (Agno runs one response's tool calls concurrently,
  and they share one SQLAlchemy session);
* enforces the per-turn tool-call budget and the stop request;
* stores the result (or the error, with its hints) under the next ``tr_<n>``
  id and returns the model's view of it.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import typing
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.agents.results import StoredResult, ToolResultStore, json_safe
from app.services.llm.errors import safe_message

logger = logging.getLogger(__name__)

DEFAULT_MAX_TOOL_CALLS: Final = 30
DEFAULT_MAX_DRAW_CALLS: Final = 4
# Round trips to the model in one turn. Each tool batch costs one request,
# so this sits a little above the tool budget; past it the runner cancels
# the run instead of letting a model that keeps asking for refused tools
# spend plan quota until the user presses Stop.
DEFAULT_MAX_MODEL_REQUESTS: Final = 36
# Tool calls the model may still attempt after the budget is used up (they
# are refused) before the runner ends the turn.
DEFAULT_TOOL_CALL_GRACE: Final = 3
# Wall-clock ceiling of one turn, whatever the model and the tools do.
DEFAULT_TURN_SECONDS: Final = 600.0

ToolImpl = Callable[..., Awaitable["ToolOutput"]]


class ToolError(Exception):
    """An expected tool failure: the model gets the message and the hints."""

    def __init__(self, message: str, *, hints: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hints = hints or {}


@dataclass(slots=True)
class ToolOutput:
    """What a tool produced: full ``data`` (stored) and an optional compact view."""

    data: Any
    summary: str = ""
    model_view: Any = None
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AttachedImage:
    """A chart snapshot the client sent with this turn."""

    content: bytes
    mime_type: str
    width: int | None = None
    height: int | None = None


@dataclass(slots=True)
class TurnLimits:
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    max_draw_calls: int = DEFAULT_MAX_DRAW_CALLS
    max_model_requests: int = DEFAULT_MAX_MODEL_REQUESTS
    tool_call_grace: int = DEFAULT_TOOL_CALL_GRACE
    max_turn_seconds: float = DEFAULT_TURN_SECONDS


@dataclass
class ToolEnv:
    """Everything one turn's tools may touch. Built by the runner, one per turn."""

    db: Session
    user_id: int
    session_id: str
    message_id: str
    run_id: str
    symbol: str
    exchange: str
    timeframe: str
    ohlcv: Any
    indicators: Any
    annotations: Any
    settings: Any
    store: ToolResultStore
    model_provider: str = ""
    model_slug: str = ""
    market: Any = None
    catalog: Any = None
    image: AttachedImage | None = None
    vision_allowed: bool = False
    vision_note: str | None = None
    limits: TurnLimits = field(default_factory=TurnLimits)
    clock: Callable[[], Any] | None = None
    chart_state_version: int | None = None
    # Image attachments of this turn's user message (Phase 6): their ids,
    # whether the model was shown them (vision gate), and the service the
    # image tools read them through.
    attachment_ids: list[str] = field(default_factory=list)
    attachments_sent: bool = False
    attachment_service: Any = None
    # The answer whose images this turn sends again (no_vision resend), traced.
    resend_of: str | None = None
    # (time, price) of every point map_image_to_chart returned this turn:
    # draw_annotations keeps those prices labelled estimated_image unless a
    # data result of this turn contains them.
    image_candidates: set[tuple[int, float]] = field(default_factory=set)
    # The turn's skill state (app.services.skills.apply.TurnSkills): the
    # skill the Analyst follows gives the analysis tools its parameters.
    skills: Any = None
    # Side effects the runner turns into SSE events after the tool's tool_end.
    pending_events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    annotations_created: list[str] = field(default_factory=list)
    annotations_rejected: list[dict[str, Any]] = field(default_factory=list)
    block_ids: list[str] = field(default_factory=list)
    draw_calls: int = 0
    calls_made: int = 0
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    # Persists one block row and returns its id (set by the runner).
    save_block: Callable[[Any], str] | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def model_label(self) -> str:
        return f"{self.model_provider}/{self.model_slug}" if self.model_slug else ""

    def emit(self, event: str, data: dict[str, Any]) -> None:
        self.pending_events.append((event, data))

    def take_events(self) -> list[tuple[str, dict[str, Any]]]:
        events, self.pending_events = self.pending_events, []
        return events

    def evidence_ids(self) -> list[str]:
        """Ids of the successful data results so far (an annotation's evidence).

        Action results (a drawing, a block) only echo what the model chose,
        so they never count as evidence (app/agents/tool_kinds.py).
        """
        return self.store.evidence_ids()

    @property
    def budget_left(self) -> bool:
        return self.calls_made < self.limits.max_tool_calls and not self.store.full

    async def invoke(self, name: str, impl: ToolImpl, kwargs: dict[str, Any]) -> str:
        args = {k: json_safe(v) for k, v in kwargs.items()}
        async with self._lock:
            if self.stop.is_set():
                return _refusal("the user stopped this turn; do not call more tools")
            if not self.budget_left:
                return _refusal(
                    f"the tool call budget of {self.limits.max_tool_calls} for this turn is "
                    "used up; answer with what you have"
                )
            self.calls_made += 1
            stored = await self._run(name, impl, kwargs, args)
            return stored.model_payload()

    async def refuse_arguments(self, name: str, kwargs: dict[str, Any], message: str) -> str:
        """Store a call whose arguments failed validation, as a failed result.

        It counts against the turn's budget like any call: otherwise a model
        repeating a malformed call would never run out of attempts.
        """
        args = {k: json_safe(v) for k, v in kwargs.items()}
        async with self._lock:
            if self.stop.is_set():
                return _refusal("the user stopped this turn; do not call more tools")
            if not self.budget_left:
                return _refusal(
                    f"the tool call budget of {self.limits.max_tool_calls} for this turn is "
                    "used up; answer with what you have"
                )
            self.calls_made += 1
            stored = self.store.add(
                name, args, ok=False, data={"message": message, "hints": {}}, summary=message
            )
            return stored.model_payload()

    async def _run(
        self, name: str, impl: ToolImpl, kwargs: dict[str, Any], args: dict[str, Any]
    ) -> StoredResult:
        try:
            output = await impl(self, **kwargs)
        except ToolError as exc:
            return self.store.add(
                name,
                args,
                ok=False,
                data={"message": exc.message, "hints": json_safe(exc.hints)},
                summary=exc.message,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message, hints = _expected_error(exc)
            if message is None:
                logger.exception("Tool %s failed", name)
                message = "the tool failed with an internal error"
            # A failed call may have left the session mid-transaction.
            self.db.rollback()
            return self.store.add(
                name,
                args,
                ok=False,
                data={"message": message, "hints": hints},
                summary=message,
            )
        return self.store.add(
            name,
            args,
            ok=True,
            data=output.data,
            summary=output.summary,
            model_view=output.model_view,
            notes=output.notes,
        )


def _validation_text(exc: ValidationError, param: str) -> str:
    """Pydantic errors as short "where: what" lines (no input values echoed)."""
    parts = []
    for error in exc.errors(include_url=False, include_input=False)[:6]:
        where = ".".join([param, *(str(p) for p in error.get("loc", ()))])
        parts.append(f"{where}: {error.get('msg', 'invalid')}")
    return "invalid arguments: " + "; ".join(parts)


def _refusal(message: str) -> str:
    import json

    return json.dumps({"ok": False, "error": {"message": message}})


def _expected_error(exc: Exception) -> tuple[str | None, dict[str, Any]]:
    """A user-safe message for the known service errors, else (None, {})."""
    from app.adapters.openalgo.errors import GatewayError
    from app.services.chart.errors import ChartError
    from app.services.indicator_params import IndicatorError
    from app.services.ohlcv_service import BarsRequestError
    from app.services.timeframe_rules import TimeframeRuleError

    if isinstance(exc, ChartError):
        return safe_message(exc.message, limit=500), json_safe(exc.hints)
    if isinstance(exc, GatewayError):
        return safe_message(f"OpenAlgo: {exc}"), {}
    if isinstance(exc, (IndicatorError, BarsRequestError, TimeframeRuleError)):
        return safe_message(exc, limit=500), {}
    if isinstance(exc, (ValueError, LookupError)):
        return safe_message(exc, limit=500), {}
    return None, {}


def bind_tool(env: ToolEnv, impl: ToolImpl) -> Callable[..., Awaitable[str]]:
    """The Agno-facing function for ``impl``, bound to ``env``.

    The wrapper's ``__signature__`` and ``__annotations__`` are ``impl``'s
    without ``env``, so Agno builds the same JSON schema (and the same
    pydantic argument validation) as for a plain function.
    """
    name = impl.__name__
    signature = inspect.signature(impl)
    hints = typing.get_type_hints(impl)
    params = list(signature.parameters.values())
    if not params or params[0].name != "env":
        raise TypeError(f"tool {name} must take env as its first parameter")
    exposed = [p.replace(annotation=hints.get(p.name, Any)) for p in params[1:]]

    # Agno validates arguments too, but checking here as well means a tool
    # body always receives its declared types (pydantic models, not dicts)
    # whoever calls it, and a bad argument becomes a stored failed result
    # the model can read instead of an exception.
    adapters = {p.name: TypeAdapter(p.annotation) for p in exposed}

    async def tool(**kwargs: Any) -> str:
        unknown = sorted(set(kwargs) - set(adapters))
        if unknown:
            return await env.refuse_arguments(name, kwargs, f"unknown argument(s): {unknown}")
        coerced: dict[str, Any] = {}
        for key, value in kwargs.items():
            try:
                coerced[key] = adapters[key].validate_python(value)
            except ValidationError as exc:
                return await env.refuse_arguments(name, kwargs, _validation_text(exc, key))
        return await env.invoke(name, impl, coerced)

    tool.__name__ = name
    tool.__qualname__ = name
    tool.__doc__ = impl.__doc__
    tool.__module__ = impl.__module__
    tool.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=exposed, return_annotation=str
    )
    tool.__annotations__ = {p.name: p.annotation for p in exposed} | {"return": str}
    return tool
