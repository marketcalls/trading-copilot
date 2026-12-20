"""JSON API of the Learning page: decide proposals, manage best practices and memories.

Every route needs a login; unsafe methods need the X-CSRF-Token header (the
app-wide CSRF middleware). Errors are ``{detail, error_type}``, the shape
static/js/learning/api.js reads.

Proposals (nothing reaches memory, best practices or preferences without one
of these clicks):

- GET  /api/learning/proposals?status=&kind=&run=&limit=: ``{proposals: [...]}``.
- GET  /api/learning/proposals/{id}: one proposal.
- POST /api/learning/proposals/{id}/approve {}: approve as proposed. A
  skill draft is only kept for Phase 8, never activated.
- POST /api/learning/proposals/{id}/edit-approve {title?, content?, scope?, reason?}.
- POST /api/learning/proposals/{id}/reject {reason}: the reason is required
  and remembered, so the Reflection agent does not propose it again without
  new evidence.
- POST /api/learning/proposals/{id}/undo {}: undo an approved preference change.

Best practices:

- GET   /api/learning/best-practices?enabled=: ``{best_practices: [...]}``.
- GET   /api/learning/best-practices/{id}: one, with its versions.
- PATCH /api/learning/best-practices/{id} {title?, body?, rules?, scope?}: a
  change to the text, rules or scope saves a new version.
- POST  /api/learning/best-practices/{id}/enable and /disable.

Memories (Agno's memory table through MemoryManager, the fixed user id):

- GET    /api/learning/memories: ``{memories: [...]}``.
- GET    /api/learning/memories/{id}.
- PATCH  /api/learning/memories/{id} {memory?, topics?, scope?}.
- DELETE /api/learning/memories/{id}: 204.

Reflection runs live in learning_reflect.py; the HTML partials the page
swaps in after each action live in learning_pages.py.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_current_user, get_db
from app.config import Settings
from app.db.models import User
from app.services.learning import best_practices, proposals
from app.services.learning import memory_store as memory_mod
from app.services.learning.best_practices import BestPracticeNotFoundError
from app.services.learning.memory_store import (
    MemoryNotFoundError,
    MemoryStoreError,
    MemoryValidationError,
)
from app.services.learning.proposals import (
    ProposalNotFoundError,
    ProposalStateError,
    ProposalValidationError,
)

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE: Final = {"Cache-Control": "no-store"}
MAX_BODY_BYTES: Final = 64 * 1024
# Proposal and best practice ids are UUIDs; Agno memory ids are UUIDs too.
# Anything else is refused before it reaches a query.
_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STORE_UNAVAILABLE: Final = "The memory store could not be reached. Check the logs and try again."


class BodyError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _problem(message: str, status_code: int, error_type: str = "invalid_request") -> JSONResponse:
    return _json({"detail": message, "error_type": error_type}, status_code)


def _not_found(what: str) -> JSONResponse:
    return _problem(f"{what} not found", 404, "not_found")


async def _read_json(request: Request) -> dict[str, Any]:
    """A small JSON object body (or nothing), size-checked before and while reading."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise BodyError("invalid Content-Length")
        if int(declared) > MAX_BODY_BYTES:
            raise BodyError("request body is too large", 413)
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


def _store(settings: Settings) -> memory_mod.MemoryStore:
    return memory_mod.memory_store_for(settings.resolved_data_dir)


def _guarded(action: Callable[[], Any], what: str) -> Any:
    """Run a service call and map its errors to HTTP answers.

    The services raise typed errors with messages written for the user, so
    those messages are passed through; anything unexpected is logged and
    answered with a generic text (no internals reach the page).
    """
    try:
        return action()
    except (ProposalNotFoundError, BestPracticeNotFoundError, MemoryNotFoundError):
        return _not_found(what)
    except ProposalStateError as exc:
        return _problem(str(exc), 409, "conflict")
    except (ProposalValidationError, MemoryValidationError, ValueError) as exc:
        # ScopeError and PreferenceError are ValueErrors with user-facing text.
        return _problem(str(exc), 422, "invalid_content")
    except MemoryStoreError:
        logger.exception("Memory store write failed")
        return _problem(STORE_UNAVAILABLE, 503, "store_unavailable")


def _valid_id(value: str) -> str | None:
    return value if _ID.match(value or "") else None


# Proposals.


@router.get("/api/learning/proposals")
def list_proposals(
    status: str | None = Query(default=None, max_length=16),
    kind: str | None = Query(default=None, max_length=16),
    run: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        rows = proposals.list_proposals(
            db, status=status or None, kind=kind or None, reflection_run_id=run or None, limit=limit
        )
    except ProposalValidationError as exc:
        return _problem(str(exc), 400)
    return _json({"proposals": [proposals.to_dict(r) for r in rows]})


@router.get("/api/learning/proposals/{proposal_id}")
def get_proposal(
    proposal_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    result = _guarded(lambda: proposals.to_dict(proposals.get(db, proposal_id)), "proposal")
    return result if isinstance(result, Response) else _json(result)


@router.post("/api/learning/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    try:
        await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    store = _store(settings)
    result = _guarded(
        lambda: proposals.to_dict(proposals.approve(db, proposal_id, memory_store=store)),
        "proposal",
    )
    return result if isinstance(result, Response) else _json(result)


@router.post("/api/learning/proposals/{proposal_id}/edit-approve")
async def edit_approve_proposal(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    content = body.get("content")
    if content is not None and not isinstance(content, dict):
        return _problem("content must be an object", 422, "invalid_content")
    store = _store(settings)
    result = _guarded(
        lambda: proposals.to_dict(
            proposals.edit_and_approve(
                db,
                proposal_id,
                title=body.get("title"),
                content=content,
                scope=body.get("scope"),
                reason=body.get("reason"),
                memory_store=store,
            )
        ),
        "proposal",
    )
    return result if isinstance(result, Response) else _json(result)


@router.post("/api/learning/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    reason = body.get("reason")
    # The reason is what keeps the Reflection agent from asking again, so it
    # is required here even though the service accepts none.
    if not isinstance(reason, str) or not reason.strip():
        return _problem("give a reason for rejecting it", 422, "invalid_content")
    result = _guarded(
        lambda: proposals.to_dict(proposals.reject(db, proposal_id, reason)), "proposal"
    )
    return result if isinstance(result, Response) else _json(result)


@router.post("/api/learning/proposals/{proposal_id}/undo")
async def undo_proposal(
    proposal_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(proposal_id) is None:
        return _not_found("proposal")
    try:
        await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    result = _guarded(lambda: proposals.undo_preference(db, proposal_id), "proposal")
    return result if isinstance(result, Response) else _json({"undo": result})


# Best practices.


@router.get("/api/learning/best-practices")
def list_best_practices(
    enabled: bool | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    rows = best_practices.list_best_practices(db, enabled_only=bool(enabled))
    return _json({"best_practices": rows})


@router.get("/api/learning/best-practices/{best_practice_id}")
def get_best_practice(
    best_practice_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(best_practice_id) is None:
        return _not_found("best practice")
    result = _guarded(lambda: best_practices.get(db, best_practice_id), "best practice")
    return result if isinstance(result, Response) else _json(result)


@router.patch("/api/learning/best-practices/{best_practice_id}")
async def edit_best_practice(
    best_practice_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    if _valid_id(best_practice_id) is None:
        return _not_found("best practice")
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    rules = body.get("rules")
    if rules is not None and not (
        isinstance(rules, list) and all(isinstance(r, str) for r in rules)
    ):
        return _problem("rules must be a list of texts", 422, "invalid_content")
    body_text = body.get("body")
    if body_text is not None and not isinstance(body_text, str):
        return _problem("body must be a text", 422, "invalid_content")
    result = _guarded(
        lambda: best_practices.edit(
            db,
            best_practice_id,
            title=body.get("title"),
            body=body_text,
            rules=rules,
            scope=body.get("scope"),
        ),
        "best practice",
    )
    return result if isinstance(result, Response) else _json(result)


async def _toggle(best_practice_id: str, request: Request, db: Session, on: bool) -> Response:
    if _valid_id(best_practice_id) is None:
        return _not_found("best practice")
    try:
        await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    result = _guarded(lambda: best_practices.set_enabled(db, best_practice_id, on), "best practice")
    return result if isinstance(result, Response) else _json(result)


@router.post("/api/learning/best-practices/{best_practice_id}/enable")
async def enable_best_practice(
    best_practice_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _toggle(best_practice_id, request, db, True)


@router.post("/api/learning/best-practices/{best_practice_id}/disable")
async def disable_best_practice(
    best_practice_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    return await _toggle(best_practice_id, request, db, False)


# Memories.


def _store_call(action: Callable[[], Any]) -> Any:
    """A memory call; an unreadable Agno file is a 503, not a crash."""
    try:
        return _guarded(action, "memory")
    except Exception:
        logger.exception("Memory store call failed")
        return _problem(STORE_UNAVAILABLE, 503, "store_unavailable")


@router.get("/api/learning/memories")
def list_memories(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    result = _store_call(lambda: memory_mod.list_memories(db, _store(settings)))
    return result if isinstance(result, Response) else _json({"memories": result})


@router.get("/api/learning/memories/{memory_id}")
def get_memory(
    memory_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(memory_id) is None:
        return _not_found("memory")
    result = _store_call(lambda: memory_mod.get_memory(db, _store(settings), memory_id))
    return result if isinstance(result, Response) else _json(result)


@router.patch("/api/learning/memories/{memory_id}")
async def edit_memory(
    memory_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(memory_id) is None:
        return _not_found("memory")
    try:
        body = await _read_json(request)
    except BodyError as exc:
        return _problem(exc.message, exc.status_code)
    memory = body.get("memory")
    if memory is not None and not isinstance(memory, str):
        return _problem("memory must be a text", 422, "invalid_content")
    topics = body.get("topics")
    if topics is not None and not (
        isinstance(topics, list) and all(isinstance(t, str) for t in topics)
    ):
        return _problem("topics must be a list of texts", 422, "invalid_content")
    result = _store_call(
        lambda: memory_mod.update_memory(
            db,
            _store(settings),
            memory_id,
            memory=memory,
            topics=topics,
            scope=body.get("scope"),
        )
    )
    return result if isinstance(result, Response) else _json(result)


@router.delete("/api/learning/memories/{memory_id}")
def delete_memory(
    memory_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    if _valid_id(memory_id) is None:
        return _not_found("memory")
    result = _store_call(lambda: memory_mod.delete_memory(db, _store(settings), memory_id))
    if isinstance(result, Response):
        return result
    return Response(status_code=204, headers=NO_STORE)
