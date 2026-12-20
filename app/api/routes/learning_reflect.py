"""Start a Reflection run and list past runs (the Learning page's button).

JSON API (every route needs a login; POSTs need the X-CSRF-Token header,
enforced app-wide by the CSRF middleware):

- POST /api/learning/reflect {since?, symbol?, timeframe?, stream?: bool}:
  start a run. With ``stream`` true (the default) the answer is the run's
  server-sent events (app/services/learning/reflection_runs.py: start,
  delta, tool_start, tool_end, proposal, done, error). With ``stream``
  false it is 202 ``{run_id, status: "running", poll}`` and the run goes on
  in the background; poll ``GET /api/learning/runs/{run_id}``. 409 when a
  run is already going (one at a time).
- GET  /api/learning/runs?limit=: ``{runs: [...], active: run_id | null}``,
  newest first, each with its proposals (id, kind, title, status).
- GET  /api/learning/runs/{run_id}: one run with its proposals.
- POST /api/learning/runs/{run_id}/stop: stop the running run.

A run executes in its own task, so a closed tab does not cut it short.
There is no scheduled or background reflection: a run starts only here or
from a chat request (app/agents/router.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.services.learning import reflection_runs
from app.services.learning.reflection_runs import (
    GATE,
    ReflectionBusyError,
    ReflectionDeps,
    ReflectionRequest,
    ReflectionRunService,
)

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 16 * 1024
MAX_FILTER_CHARS: Final = 64
SHUTDOWN_GRACE_SECONDS: Final = 5.0


class BodyError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, error_type: str = "invalid_request") -> JSONResponse:
    return _json({"detail": message, "error_type": error_type}, status_code)


# Lifecycle.


async def on_startup(app: FastAPI) -> None:
    # No run is alive yet: a row still 'running' died with the previous process.
    factory = getattr(app.state, "session_factory", None)
    if factory is None:
        return
    try:
        with factory() as db:
            swept = reflection_runs.sweep_interrupted(db)
    except Exception:
        logger.exception("Interrupted reflection runs could not be swept")
        return
    if swept:
        logger.info("Marked %d interrupted reflection run(s) as errors", swept)


async def on_shutdown(app: FastAPI) -> None:
    active = await GATE.stop()
    task = active.task if active is not None else None
    if task is not None and not task.done():
        task.cancel()
        # Let the run's cancel handler store what it produced.
        await asyncio.wait([task], timeout=SHUTDOWN_GRACE_SECONDS)


def build_service(request: Request) -> ReflectionRunService:
    state = request.app.state
    return ReflectionRunService(
        ReflectionDeps(
            session_factory=state.session_factory,
            llm_service=state.llm_service,
            clock=getattr(state, "copilot_clock", None),
        )
    )


# Body.


async def _read_body(request: Request) -> dict[str, Any]:
    """A small JSON object, or form fields (an HTMX form), or nothing."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise BodyError("invalid Content-Length")
        if int(declared) > MAX_BODY_BYTES:
            raise BodyError("request body is too large", 413)
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
        form = await request.form()
        return {k: v for k, v in form.items() if isinstance(v, str)}
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise BodyError("request body is too large", 413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise BodyError("body must be JSON") from None
    if not isinstance(body, dict):
        raise BodyError("body must be a JSON object")
    return body


def _filter(body: dict[str, Any], name: str) -> str | None:
    value = body.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value.strip()) > MAX_FILTER_CHARS:
        raise BodyError(f"{name} must be a short text")
    return value.strip()


def _since(body: dict[str, Any]) -> str | None:
    value = _filter(body, "since")
    if value is None:
        return None
    from datetime import datetime

    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise BodyError("since must be an ISO date such as 2026-12-01") from None
    return value


def _stream_flag(body: dict[str, Any]) -> bool:
    value = body.get("stream", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "1", "false", "0"):
        return value.lower() in ("true", "1")
    raise BodyError("stream must be true or false")


def _symbol(body: dict[str, Any]) -> str | None:
    value = _filter(body, "symbol")
    return value.upper() if value else None


def _timeframe(body: dict[str, Any]) -> str | None:
    value = _filter(body, "timeframe")
    if value is None:
        return None
    from app.services.chart.common import timeframe_code
    from app.services.chart.errors import ChartError

    try:
        return timeframe_code(value)
    except ChartError as exc:
        raise BodyError(exc.message) from None


# Routes.


@router.post("/api/learning/reflect")
async def reflect(
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    try:
        body = await _read_body(request)
        run_request = ReflectionRequest(
            user_id=user.id,
            trigger="button",
            since=_since(body),
            symbol=_symbol(body),
            timeframe=_timeframe(body),
        )
        streamed = _stream_flag(body)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    service = build_service(request)
    try:
        active = service.begin(run_request)
    except ReflectionBusyError as exc:
        return _problem(str(exc), 409, "busy")

    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def emit(event: str, data: dict[str, Any]) -> None:
        if streamed:
            await queue.put((event, data))

    async def run() -> None:
        try:
            await service.run(active, run_request, emit)
        finally:
            await queue.put(None)

    active.task = asyncio.create_task(run(), name=f"reflection-run-{active.run_id}")
    if not streamed:
        return _json(
            {
                "run_id": active.run_id,
                "status": "running",
                "poll": f"/api/learning/runs/{active.run_id}",
            },
            202,
        )

    async def stream() -> AsyncIterator[str]:
        # The run keeps going if the browser goes away; only this stream stops.
        while True:
            item = await queue.get()
            if item is None:
                return
            yield reflection_runs.format_event(*item)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={**NO_STORE, "X-Accel-Buffering": "no", "X-Reflection-Run": active.run_id},
    )


@router.get("/api/learning/runs")
def list_runs(
    limit: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    active = GATE.current()
    return _json(
        {
            "runs": reflection_runs.list_runs(db, limit),
            "active": active.run_id if active is not None else None,
        }
    )


@router.get("/api/learning/runs/{run_id}")
def get_run(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    run = reflection_runs.get_run(db, run_id[:64])
    if run is None:
        return _problem("run not found", 404, "not_found")
    return _json(run)


@router.post("/api/learning/runs/{run_id}/stop")
async def stop_run(
    run_id: str,
    user: User = Depends(get_current_user),
) -> Response:
    active = await GATE.stop(run_id[:64])
    if active is None:
        return _json({"stopped": False})
    return _json({"stopped": True, "run_id": active.run_id})
