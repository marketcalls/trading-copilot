"""Start a Skill-builder run, list runs, and replay-test a skill version.

JSON API (every route needs a login; POSTs need the X-CSRF-Token header,
enforced app-wide by the CSRF middleware). Errors are ``{detail,
error_type}``.

- POST /api/skills/build {stream?: bool}: start a run (the Skills page's
  "Build skills" button). With ``stream`` true (the default) the answer is
  the run's server-sent events (app/services/skills/builder_runs.py: start,
  delta, tool_start, tool_end, draft, replay, done, error). With ``stream``
  false it is 202 ``{run_id, status: "running", poll}``; poll
  ``GET /api/skills/build/runs/{run_id}``. 409 when a run is already going.
- GET  /api/skills/build/runs?limit=: ``{runs: [...], active: run_id | null}``.
- GET  /api/skills/build/runs/{run_id}: one run with the versions it drafted.
- POST /api/skills/build/runs/{run_id}/stop: stop the running run.
- POST /api/skills/{skill_id}/versions/{version}/test: replay that version
  against past lessons (deterministic, no model, no OpenAlgo call) and
  store the test run; the answer is the run with its pass rate, the
  previous version's pass rate and per-lesson results. 409 while another
  replay is running.
- GET  /api/skills/replay-tolerance: ``{price_atr, time_bars, defaults}``,
  the geometry-match tolerance replay uses (app setting ``replay_tolerance``).
- PUT  /api/skills/replay-tolerance {price_atr, time_bars}: change it
  (price_atr above 0 and at most 5 ATR, time_bars 0 to 50); 422 otherwise.

A build run executes in its own task, so a closed tab does not cut it short.
There is no scheduled build: a run starts only here or from a chat request
(app/agents/router.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.db.models import User
from app.services.skills import builder_runs
from app.services.skills.builder_runs import (
    GATE,
    BuilderDeps,
    BuilderRequest,
    SkillBuilderBusyError,
    SkillBuilderRunService,
)

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 4 * 1024
SHUTDOWN_GRACE_SECONDS: Final = 5.0
MAX_VERSION: Final = 100_000
_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
            swept = builder_runs.sweep_interrupted(db)
    except Exception:
        logger.exception("Interrupted skill-builder runs could not be swept")
        swept = 0
    if swept:
        logger.info("Marked %d interrupted skill-builder run(s) as errors", swept)
    # Replay test runs too: a 'running' row left by a restart would disable
    # the version's Test button for ever and block its approval.
    from app.services.skills import replay

    try:
        with factory() as db:
            tests = replay.sweep_interrupted(db)
    except Exception:
        logger.exception("Interrupted replay test runs could not be swept")
        return
    if tests:
        logger.info("Marked %d interrupted replay test run(s) as errors", tests)


async def on_shutdown(app: FastAPI) -> None:
    active = await GATE.stop()
    task = active.task if active is not None else None
    if task is not None and not task.done():
        task.cancel()
        await asyncio.wait([task], timeout=SHUTDOWN_GRACE_SECONDS)


def build_service(request: Request) -> SkillBuilderRunService:
    state = request.app.state
    return SkillBuilderRunService(
        BuilderDeps(
            session_factory=state.session_factory,
            llm_service=state.llm_service,
            clock=getattr(state, "copilot_clock", None),
        )
    )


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


def _stream_flag(body: dict[str, Any]) -> bool:
    value = body.get("stream", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "1", "false", "0"):
        return value.lower() in ("true", "1")
    raise BodyError("stream must be true or false")


# Build runs.


@router.post("/api/skills/build")
async def build_skills(
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    try:
        body = await _read_body(request)
        streamed = _stream_flag(body)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    run_request = BuilderRequest(user_id=user.id, trigger="button")
    service = build_service(request)
    try:
        active = service.begin(run_request)
    except SkillBuilderBusyError as exc:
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

    active.task = asyncio.create_task(run(), name=f"skill-builder-run-{active.run_id}")
    if not streamed:
        return _json(
            {
                "run_id": active.run_id,
                "status": "running",
                "poll": f"/api/skills/build/runs/{active.run_id}",
            },
            202,
        )

    async def stream() -> AsyncIterator[str]:
        # The run keeps going if the browser goes away; only this stream stops.
        while True:
            item = await queue.get()
            if item is None:
                return
            yield builder_runs.format_event(*item)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={**NO_STORE, "X-Accel-Buffering": "no", "X-Skill-Builder-Run": active.run_id},
    )


@router.get("/api/skills/replay-tolerance")
def get_replay_tolerance(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    from app.services.skills import replay

    current = replay.load_tolerance(db)
    return _json({**current.to_dict(), "defaults": replay.DEFAULT_TOLERANCE.to_dict()})


@router.put("/api/skills/replay-tolerance")
async def put_replay_tolerance(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    from app.services.skills import replay

    try:
        body = await _read_body(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    try:
        saved = await run_in_threadpool(replay.save_tolerance, db, body)
    except replay.ReplayError as exc:
        return _problem(str(exc), 422, "invalid_content")
    return _json({**saved.to_dict(), "defaults": replay.DEFAULT_TOLERANCE.to_dict()})


@router.get("/api/skills/build/runs")
def list_build_runs(
    limit: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    active = GATE.current()
    return _json(
        {
            "runs": builder_runs.list_runs(db, limit),
            "active": active.run_id if active is not None else None,
        }
    )


@router.get("/api/skills/build/runs/{run_id}")
def get_build_run(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    run = builder_runs.get_run(db, run_id[:64])
    if run is None:
        return _problem("run not found", 404, "not_found")
    return _json(run)


@router.post("/api/skills/build/runs/{run_id}/stop")
async def stop_build_run(
    run_id: str,
    user: User = Depends(get_current_user),
) -> Response:
    active = await GATE.stop(run_id[:64])
    if active is None:
        return _json({"stopped": False})
    return _json({"stopped": True, "run_id": active.run_id})


# Replay test of one version.


def _replay(request: Request, skill_id: str, version: int, user_id: int) -> Response:
    from app.services.skills import replay, service

    # The same lock as the Skill-builder's run_replay tool (replay.REPLAY_LOCK).
    if not replay.REPLAY_LOCK.acquire(blocking=False):
        return _problem("a replay is already running; try again when it finishes", 409, "busy")
    try:
        with request.app.state.session_factory() as db:
            try:
                row = service.get_version(db, skill_id, version)
            except service.SkillNotFoundError:
                return _problem("skill version not found", 404, "not_found")
            try:
                return _json(replay.run_test(db, row.id, user_id=user_id))
            except replay.ReplayError as exc:
                return _problem(str(exc), 422, "invalid_content")
    finally:
        replay.REPLAY_LOCK.release()


@router.post("/api/skills/{skill_id}/versions/{version}/test")
async def test_version(
    skill_id: str,
    version: int,
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    if not _ID.match(skill_id or "") or not 1 <= version <= MAX_VERSION:
        return _problem("skill version not found", 404, "not_found")
    # Replay is synchronous database and numpy work: keep it off the event loop.
    return await run_in_threadpool(_replay, request, skill_id, version, user.id)
