"""Chat with the Analyst agent: sessions, streamed turns, stop, render blocks.

JSON API (every route needs a login; POSTs need the X-CSRF-Token header,
enforced app-wide by the CSRF middleware):

- POST /api/chat/sessions {title?}: create a chat (201).
- GET  /api/chat/sessions: ``{sessions: [...], model: {provider, slug, vision} | null}``.
- GET  /api/chat/sessions/{id}: the chat with its messages, each with its
  trace (model, tools, facts, annotations, usage) and its blocks.
- POST /api/chat/{session_id}/messages {text, chart?: {symbol, exchange,
  timeframe, visible_range?: {from, to}}, image?: {mime_type, data},
  image_requested?: bool, attachment_ids?: [id]}: one turn,
  streamed as server-sent events (see app/agents/sse.py for the event order
  and payloads). image_requested says the user wanted the chart image but
  the browser held it back for a model it believed blind: the turn then
  carries the no_vision warning, or image_not_attached when the server's
  model can in fact see images (the choice is never dropped silently).
  attachment_ids are uploaded images (app/api/routes/attachments.py), checked
  for ownership, unsent state and the upload limits; text may be empty when
  images are attached. They go to the model only when it has vision;
  otherwise the turn carries a no_vision warning naming them.
- POST /api/chat/{session_id}/stop: stop the running turn.
- GET  /api/chat/blocks/{block_id}: the block's HTML fragment, rendered here
  from server-filled values (tables, stat tiles; charts as a container).
- GET  /api/chat/blocks/{block_id}/data?chart=N&theme=: the JSON a chart
  container mounts (bars, indicator series, drawings with their native form).

The model never reaches the browser's HTML directly: message text is
rendered by app/agents/markdown.py (escape first) and blocks only carry
values copied from stored tool results.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import math
from collections.abc import AsyncIterator
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.agents import persistence, sse
from app.agents.env import AttachedImage, TurnLimits
from app.agents.markdown import render_markdown
from app.agents.runner import (
    ChatRunner,
    RunnerDeps,
    TurnBusyError,
    TurnRegistry,
    TurnRequest,
)
from app.api.deps import get_current_user, get_db, get_settings_service
from app.db.models import ChatBlock, ChatMessage, ChatSession, User
from app.db.repositories import chat as chat_repo
from app.services.agent_limits import load_agent_limits
from app.services.chart import semantics
from app.services.chart.common import series_identity, timeframe_code
from app.services.chart.errors import ChartError
from app.services.settings_service import SettingsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 8 * 1024 * 1024
MAX_TEXT: Final = 8000
MAX_IMAGE_BYTES: Final = 4 * 1024 * 1024
# 2200-01-01: a visible range bound past this is not a chart time.
MAX_EPOCH: Final = 7_258_118_400
IMAGE_TYPES: Final[dict[str, bytes]] = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
}
BLOCK_TEMPLATES: Final[dict[str, str]] = {
    "table": "partials/chat/_block_table.html",
    "chart": "partials/chat/_block_chart.html",
    "dashboard": "partials/chat/_block_dashboard.html",
}


class RequestError(ValueError):
    """A malformed chat request (HTTP 400, or 413 for size)."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# Lifecycle and dependencies.


# How long shutdown waits for cancelled turns to store what they produced.
SHUTDOWN_GRACE_SECONDS: Final = 5.0


async def on_startup(app: FastAPI) -> None:
    app.state.chat_turns = TurnRegistry()
    # No turn runs yet: an answer still marked 'streaming' died with the
    # previous process (a reload or crash mid-turn) and would otherwise stay
    # a blank bubble forever.
    factory = getattr(app.state, "session_factory", None)
    if factory is None:
        return
    try:
        with factory() as db:
            swept = persistence.sweep_interrupted(db)
    except Exception:
        logger.exception("Interrupted chat answers could not be swept")
        return
    if swept:
        logger.info("Marked %d interrupted chat answer(s) as errors", swept)


async def on_shutdown(app: FastAPI) -> None:
    registry: TurnRegistry | None = getattr(app.state, "chat_turns", None)
    if registry is None:
        return
    tasks: list[asyncio.Task[None]] = []
    for session_id in registry.session_ids():
        turn = await registry.stop(session_id)
        if turn is not None and turn.task is not None and not turn.task.done():
            turn.task.cancel()
            tasks.append(turn.task)
    if tasks:
        # Let each turn's cancel handler store its partial answer before the
        # loop closes; a turn that does not finish in time is swept as
        # interrupted at the next startup.
        await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_SECONDS)


def get_turns(request: Request) -> TurnRegistry:
    registry = getattr(request.app.state, "chat_turns", None)
    if registry is None:
        registry = request.app.state.chat_turns = TurnRegistry()
    return registry  # type: ignore[no-any-return]


def _market(state: Any) -> Any:
    if getattr(state, "gateway", None) is None:
        return None
    try:
        from app.services.market_service import get_market_service
    except ImportError:
        return None
    try:
        return get_market_service(state)
    except Exception:
        logger.exception("The market service could not be built")
        return None


def build_runner(request: Request) -> ChatRunner:
    state = request.app.state
    settings = getattr(state, "settings", None)
    return ChatRunner(
        RunnerDeps(
            session_factory=state.session_factory,
            llm_service=state.llm_service,
            ohlcv=state.ohlcv_service,
            settings_service=state.settings_service,
            data_dir=getattr(settings, "resolved_data_dir", None),
            catalog=getattr(state, "indicator_catalog", None),
            gateway=getattr(state, "gateway", None),
            market=_market(state),
            clock=getattr(state, "copilot_clock", None),
            history_floor=getattr(settings, "history_floor", None),
            limits=_turn_limits(state),
        )
    )


def _turn_limits(state: Any) -> TurnLimits:
    """The saved per-turn limits (Settings, Agents tab); the defaults if unreadable."""
    try:
        with state.session_factory() as db:
            return load_agent_limits(db).turn_limits()
    except Exception:
        logger.exception("The agent limits could not be read; using the defaults")
        return TurnLimits()


# Helpers.


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, error_type: str = "invalid_request") -> JSONResponse:
    return _json({"detail": message, "error_type": error_type}, status_code)


async def _read_body(request: Request) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None:
        # Parse first, compare outside the try: RequestError is a ValueError,
        # so raising the 413 inside it would turn into a 400.
        try:
            size = int(declared)
        except ValueError:
            raise RequestError("invalid Content-Length") from None
        if size < 0:
            raise RequestError("invalid Content-Length")
        if size > MAX_BODY_BYTES:
            raise RequestError("request body is too large", 413)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise RequestError("request body is too large", 413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise RequestError("body must be JSON") from exc
    if not isinstance(body, dict):
        raise RequestError("body must be a JSON object")
    return body


def _image(raw: Any) -> AttachedImage | None:
    """A validated PNG or JPEG snapshot, or None. Never trusts the declared type."""
    if raw in (None, "", {}):
        return None
    if isinstance(raw, str) and raw.startswith("data:"):
        head, _, data = raw.partition(",")
        mime = head[5:].split(";", 1)[0]
    elif isinstance(raw, dict):
        mime, data = str(raw.get("mime_type") or ""), str(raw.get("data") or "")
    else:
        raise RequestError("image must be {mime_type, data} or a data URL")
    if mime not in IMAGE_TYPES:
        raise RequestError("image must be PNG or JPEG")
    try:
        content = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise RequestError("image data is not valid base64") from None
    if not content or len(content) > MAX_IMAGE_BYTES:
        raise RequestError("image is empty or larger than 4 MB", 413)
    if not content.startswith(IMAGE_TYPES[mime]):
        raise RequestError("image content does not match its type")
    width = height = None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(content)) as picture:
            picture.verify()
            width, height = picture.size
    except Exception:
        raise RequestError("image could not be read") from None
    return AttachedImage(content=content, mime_type=mime, width=width, height=height)


def _instrument(
    db: Session, body: dict[str, Any], session: ChatSession, settings: SettingsService
) -> tuple[str, str, str | None]:
    chart = body.get("chart") if isinstance(body.get("chart"), dict) else {}
    symbol = chart.get("symbol") or body.get("symbol") or session.symbol
    exchange = chart.get("exchange") or body.get("exchange") or session.exchange
    if not symbol or not exchange:
        fallback = settings.test_symbol(db)
        symbol, exchange = fallback.symbol, fallback.exchange
    try:
        sym, ex = series_identity(symbol, exchange)
        raw_tf = chart.get("timeframe") or body.get("timeframe")
        tf = timeframe_code(raw_tf) if raw_tf else None
    except ChartError as exc:
        raise RequestError(exc.message) from exc
    return sym, ex, tf


def _visible_range(chart: dict[str, Any]) -> tuple[int, int] | None:
    """The live visible range {from, to} the browser sent, validated, or None."""
    raw = chart.get("visible_range")
    if raw in (None, {}, []):
        return None
    if not isinstance(raw, dict):
        raise RequestError("chart.visible_range must be {from, to} or null")
    bounds: list[int] = []
    for key in ("from", "to"):
        value = raw.get(key)
        if value is None:
            return None  # a chart that has not laid out yet
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RequestError(f"chart.visible_range.{key} must be epoch seconds")
        if isinstance(value, float) and not math.isfinite(value):
            raise RequestError(f"chart.visible_range.{key} must be epoch seconds")
        number = int(value)
        if not 0 <= number <= MAX_EPOCH:
            raise RequestError(f"chart.visible_range.{key} is out of range")
        bounds.append(number)
    if bounds[0] >= bounds[1]:
        raise RequestError("chart.visible_range.from must be before chart.visible_range.to")
    return bounds[0], bounds[1]


def _session_dict(row: ChatSession) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "symbol": row.symbol,
        "exchange": row.exchange,
        "teach_mode": bool(getattr(row, "teach_mode", False)),
        # Phase 9: the chat's persona (null: the default persona).
        "persona_id": getattr(row, "persona_id", None),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _block_ref(row: ChatBlock) -> dict[str, Any]:
    return {
        "block_id": row.id,
        "kind": row.kind,
        "title": row.title,
        "html_url": f"/api/chat/blocks/{row.id}",
    }


def _message_dict(row: ChatMessage, blocks: list[ChatBlock]) -> dict[str, Any]:
    model = None
    if row.model_slug:
        model = {"provider": row.model_provider, "slug": row.model_slug}
    return {
        "id": row.id,
        "role": row.role,
        "status": row.status,
        "content": row.content,
        "html": str(render_markdown(row.content)) if row.role == "assistant" else None,
        "brief": {
            "facts": row.facts or [],
            "interpretation": row.interpretation,
            "confidence": row.confidence,
            "applied": row.applied or {"memories": [], "best_practices": [], "skills": []},
        }
        if row.role == "assistant"
        else None,
        "annotations": row.annotations or {"created": [], "rejected": []},
        "tool_calls": row.tool_calls or [],
        "warnings": row.warnings or [],
        "error": row.error,
        "model": model,
        "run_id": row.run_id,
        "chart": {
            "symbol": row.chart_symbol,
            "exchange": row.chart_exchange,
            "timeframe": row.chart_timeframe,
            "state_version": row.chart_state_version,
        },
        "image_attached": row.image_attached,
        "usage": row.usage,
        "latency_ms": row.latency_ms,
        "context": row.context_trace,
        # Phase 9: the persona that shaped the answer and the agent that wrote it.
        "persona_id": row.persona_id,
        "agent": row.agent,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "blocks": [_block_ref(b) for b in blocks],
    }


async def _analyst_model(request: Request) -> dict[str, Any] | None:
    """The analyst's model as the chat badge shows it, or None (not signed in)."""
    service = getattr(request.app.state, "llm_service", None)
    if service is None:
        return None
    try:
        bound = await service.registry.model_for("analyst")
    except Exception:
        return None

    def vision() -> bool:
        from app.services.llm import discovery

        with request.app.state.session_factory() as db:
            return discovery.vision_gate(db, bound.provider, bound.slug).allowed

    return {
        "provider": bound.provider,
        "slug": bound.slug,
        "vision": await asyncio.to_thread(vision),
    }


# Sessions.


@router.post("/api/chat/sessions")
async def create_session(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        body = await _read_body(request)
    except RequestError as exc:
        return _problem(exc.message, exc.status_code)
    row = chat_repo.create_session(db, user.id, title=body.get("title"))
    return _json({"id": row.id, "session": _session_dict(row)}, 201)


@router.get("/api/chat/sessions")
async def list_sessions(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    sessions = [_session_dict(s) for s in chat_repo.list_sessions(db, user.id)]
    return _json({"sessions": sessions, "model": await _analyst_model(request)})


@router.get("/api/chat/sessions/{session_id}")
def get_session(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    row = chat_repo.get_session(db, user.id, session_id)
    if row is None:
        return _problem("chat not found", 404, "not_found")
    messages = list(chat_repo.messages(db, row.id))
    blocks = chat_repo.blocks_for(db, [m.id for m in messages])
    lessons = _lessons_by_answer(db, user.id, messages)
    images = _attachments_by_message(request, db, messages)
    sent = _images_sent_by_message(messages)
    return _json(
        {
            **_session_dict(row),
            "session": _session_dict(row),
            "messages": [
                {
                    **_message_dict(m, blocks.get(m.id, [])),
                    "lessons": lessons.get(m.id, []),
                    "attachments": images.get(m.id, []),
                    "images_sent_to_model": sent.get(m.id),
                }
                for m in messages
            ],
        }
    )


def _attachment_ids(
    request: Request,
    db: Session,
    user_id: int,
    session_id: str,
    raw: Any,
) -> list[str]:
    """Validated attachment ids of a new message (owned, unsent, within the limits).

    Read-only: nothing is written, so a request refused later (text too
    long, a turn already running) leaves nothing behind.
    """
    if raw in (None, []):
        return []
    from app.services.attachments import service_for
    from app.services.attachments.validate import UploadError

    service = service_for(request.app.state)
    try:
        rows = service.check_for_message(db, user_id, raw)
    except UploadError as exc:
        raise RequestError(exc.message, exc.status_code) from exc
    return [row.id for row in rows]


def _check_resend_of(db: Session, session_id: str, raw: Any, resend_of: Any) -> None:
    """Validate ``resend_of`` and the shape of its ids before anything is copied."""
    if not isinstance(resend_of, str) or not _is_answer_of(db, session_id, resend_of):
        raise RequestError("resend_of must name an answer of this chat")
    if not isinstance(raw, list) or not raw or not all(isinstance(i, str) for i in raw):
        raise RequestError("attachment_ids must be a list of ids")


def _resend_ids(
    request: Request, db: Session, user_id: int, session_id: str, raw: list[str]
) -> list[str]:
    """Ids for sending a chat's images again (the no_vision path), as fresh copies.

    The images already sent with this chat's messages are copied as new,
    unsent rows that share the stored files, so the first message keeps its
    own attachments. The copies are checked before they are committed; on
    any refusal they are rolled back, so no orphan rows stay behind. Called
    only once the turn has begun (a busy chat creates nothing).
    """
    from app.services.attachments import service_for
    from app.services.attachments.validate import UploadError

    service = service_for(request.app.state)
    try:
        copied = service.copy_for_resend(db, user_id, session_id, raw, commit=False)
        rows = service.check_for_message(db, user_id, copied)
    except UploadError as exc:
        db.rollback()
        raise RequestError(exc.message, exc.status_code) from exc
    except Exception:
        db.rollback()
        raise
    db.commit()
    return [row.id for row in rows]


def _is_answer_of(db: Session, session_id: str, message_id: str) -> bool:
    row = db.get(ChatMessage, message_id)
    return row is not None and row.session_id == session_id and row.role == "assistant"


def _images_sent_by_message(messages: list[ChatMessage]) -> dict[str, bool]:
    """Whether each user message's images reached the model.

    The answer that follows a user message records it in its context trace
    (``attachments.sent_to_model``); a user message without such an answer
    (still streaming, failed early) is left out, so the UI shows no claim.
    """
    out: dict[str, bool] = {}
    previous: ChatMessage | None = None
    for message in messages:
        if message.role == "assistant" and previous is not None and previous.role == "user":
            trace = message.context_trace if isinstance(message.context_trace, dict) else {}
            info = trace.get("attachments")
            if isinstance(info, dict) and isinstance(info.get("sent_to_model"), bool):
                out[previous.id] = info["sent_to_model"]
        previous = message
    return out


def _attachments_by_message(
    request: Request, db: Session, messages: list[ChatMessage]
) -> dict[str, list[dict[str, Any]]]:
    """The images each user message was sent with (ids and authenticated URLs)."""
    from app.services.attachments import service_for

    ids = [m.id for m in messages if m.role == "user"]
    return service_for(request.app.state).for_messages(db, ids)


def _lessons_by_answer(
    db: Session, user_id: int, messages: list[ChatMessage]
) -> dict[str, list[dict[str, Any]]]:
    """Lessons each answer saved: its own and those of the user message before it."""
    from app.services.lessons.service import lessons_for_messages

    found = lessons_for_messages(db, user_id, [m.id for m in messages])
    out: dict[str, list[dict[str, Any]]] = {}
    previous: ChatMessage | None = None
    for message in messages:
        if message.role == "assistant":
            merged = [*found.get(message.id, [])]
            if previous is not None and previous.role == "user":
                merged += [e for e in found.get(previous.id, []) if e not in merged]
            out[message.id] = merged
        previous = message
    return out


# Turns.


@router.post("/api/chat/{session_id}/messages")
async def post_message(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: SettingsService = Depends(get_settings_service),
    turns: TurnRegistry = Depends(get_turns),
) -> Response:
    session = chat_repo.get_session(db, user.id, session_id)
    if session is None:
        return _problem("chat not found", 404, "not_found")
    try:
        body = await _read_body(request)
        raw_ids = body.get("attachment_ids")
        resend_of = body.get("resend_of")
        if resend_of is not None and raw_ids not in (None, []):
            _check_resend_of(db, session_id, raw_ids, resend_of)
            attachment_ids: list[str] = []
        else:
            resend_of = None
            attachment_ids = _attachment_ids(request, db, user.id, session_id, raw_ids)
        has_images = bool(attachment_ids) or resend_of is not None
        text = body.get("text", "" if has_images else None)
        if not isinstance(text, str) or not (text.strip() or has_images):
            raise RequestError("text is required")
        if len(text) > MAX_TEXT:
            raise RequestError(f"text is longer than {MAX_TEXT} characters", 413)
        symbol, exchange, timeframe = _instrument(db, body, session, settings)
        chart = body.get("chart") if isinstance(body.get("chart"), dict) else {}
        visible_range = _visible_range(chart)
        image = _image(body.get("image"))
        image_requested = body.get("image_requested", False)
        if not isinstance(image_requested, bool):
            raise RequestError("image_requested must be true or false")
    except RequestError as exc:
        return _problem(exc.message, exc.status_code)
    try:
        turn = turns.begin(session_id)
    except TurnBusyError as exc:
        return _problem(str(exc), 409, "busy")
    if resend_of is not None:
        # Copies are made only now that the turn is ours: a refused or busy
        # request must not leave unsent rows behind.
        try:
            attachment_ids = _resend_ids(request, db, user.id, session_id, raw_ids)
        except RequestError as exc:
            turns.end(turn)
            return _problem(exc.message, exc.status_code)
        except Exception:
            turns.end(turn)
            raise

    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def emit(event: str, data: dict[str, Any]) -> None:
        await queue.put((event, data))

    turn_request = TurnRequest(
        user_id=user.id,
        session_id=session_id,
        text=text.strip(),
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        image=image,
        image_requested=image_requested,
        visible_range=visible_range,
        attachment_ids=attachment_ids,
        resend_of=resend_of,
    )
    runner = build_runner(request)

    async def run() -> None:
        try:
            await runner.run(turn, turn_request, emit)
        finally:
            turns.end(turn)
            await queue.put(None)

    turn.task = asyncio.create_task(run(), name=f"chat-turn-{session_id}")

    async def stream() -> AsyncIterator[str]:
        # The turn keeps running if the browser goes away; only the
        # stream to it stops.
        while True:
            item = await queue.get()
            if item is None:
                return
            yield sse.format_event(*item)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={**NO_STORE, "X-Accel-Buffering": "no"},
    )


@router.post("/api/chat/{session_id}/stop")
async def stop_turn(
    session_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    turns: TurnRegistry = Depends(get_turns),
) -> Response:
    if chat_repo.get_session(db, user.id, session_id) is None:
        return _problem("chat not found", 404, "not_found")
    turn = await turns.stop(session_id)
    if turn is None:
        return _json({"stopped": False})
    return _json({"stopped": True, "message_id": turn.message_id})


# Blocks.


@router.get("/api/chat/blocks/{block_id}", response_class=HTMLResponse)
def get_block(
    block_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    row = chat_repo.get_block(db, user.id, block_id)
    if row is None:
        return HTMLResponse("", status_code=404, headers=NO_STORE)
    return render(
        request,
        BLOCK_TEMPLATES[row.kind],
        {"block_id": row.id, "payload": row.payload},
        headers=NO_STORE,
    )


def _chart_of(row: ChatBlock, index: int) -> dict[str, Any] | None:
    payload = row.payload or {}
    if row.kind == "chart":
        return payload if index == 0 else None
    if row.kind == "dashboard":
        charts = payload.get("charts") or []
        return charts[index] if 0 <= index < len(charts) else None
    return None


@router.get("/api/chat/blocks/{block_id}/data")
def get_block_data(
    block_id: str,
    request: Request,
    chart: int = Query(0, ge=0, le=10),
    theme: str | None = Query(None, max_length=8),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: SettingsService = Depends(get_settings_service),
) -> Response:
    row = chat_repo.get_block(db, user.id, block_id)
    data = _chart_of(row, chart) if row is not None else None
    if data is None:
        return _problem("chart not found", 404, "not_found")
    chosen = semantics.theme_or_default(theme, settings.theme(db))
    return _json(
        {
            "symbol": data.get("symbol"),
            "exchange": data.get("exchange"),
            "timeframe": data.get("timeframe"),
            "title": data.get("title"),
            "bars": data.get("bars") or [],
            "indicators": data.get("indicators") or [],
            "annotations": _chart_annotations(db, user.id, data, chosen),
        }
    )


def _chart_annotations(
    db: Session, user_id: int, data: dict[str, Any], theme: str
) -> list[dict[str, Any]]:
    """Drawings for a chart block, as they are now (an accepted proposal shows solid)."""
    from app.db.models import Annotation
    from app.services.chart.annotation_service import (
        AnnotationService,
        annotation_to_dict,
        with_native,
    )

    scope = data.get("annotations")
    timeframe = data.get("timeframe")
    found: list[dict[str, Any]] = []
    if scope == "this_turn":
        for annotation_id in data.get("annotation_ids") or []:
            row = db.get(Annotation, annotation_id)
            if row is None or row.user_id != user_id or row.deleted_at is not None:
                continue
            if row.status == "rejected" or row.timeframe != timeframe:
                continue
            found.append(annotation_to_dict(row))
    elif scope == "chart" and data.get("symbol") and data.get("exchange"):
        service = AnnotationService(None)  # listing needs no bar source
        found = service.list_annotations(db, user_id, data["symbol"], data["exchange"], timeframe)
    return [with_native(a, theme=theme) for a in found]
