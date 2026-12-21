"""Settings "Models" tab: model lists, defaults, overrides, tests, the API key.

Routes:
    GET    /settings/models                     models panel (HTMX partial)
    POST   /settings/models/refresh             refresh every provider's live list
    POST   /settings/models/default             form {provider, slug}: choose the default
    POST   /settings/models/override            form or JSON {role, slug|null[, provider]}
    POST   /settings/models/{slug}/test         short streamed text test
    POST   /settings/models/{slug}/probe-image  image (vision) probe
    POST   /settings/openai-key                 store or replace the OpenAI API key
    DELETE /settings/openai-key                 delete it (POST .../delete for plain forms)
    GET    /settings/models/notice              the active provider's "New model available"
                                                notice (base.html banner)
    POST   /settings/models/notice/switch       form {provider}: one-click switch
    POST   /settings/models/notice/dismiss      form {provider}: hide that notice

Every POST works as an HTMX request (re-rendered panel plus an out-of-band
flash) and as a plain form (redirect to the Models tab with a flash). An
expected failure (a slug that is no longer listed, a bad form value) answers
400 with the re-rendered panel, because the htmx config swaps 400 and drops
the body of any other 4xx. Responses that may change a notice send the
``model-notice-changed`` HX-Trigger, so the banner in base.html reloads.

Saving an API key starts a background refresh of that provider's model list
(a finished Sign in with ChatGPT does the same for the plan, through the
model service's sign-in listener).

The OpenAI API key is write-only: it is read from the form, sealed and
dropped. Templates only get its fingerprint, and form fields are plain
strings with defaults so a 422 body can never echo the submitted value.

This module also owns the model service lifecycle: ``on_startup`` builds it
and starts the refresh schedule, ``on_shutdown`` cancels it.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_current_user, get_db, get_secrets_service
from app.core.flash import flash
from app.db.models import User
from app.db.repositories import llm_models as models_repo
from app.services.llm import openai_key, selection
from app.services.llm.base import (
    PROVIDER_KEY,
    PROVIDER_LABELS,
    PROVIDER_NAMES,
    PROVIDER_PLAN,
    ROLE_LABELS,
    ROLES,
)
from app.services.llm.errors import LLMError, limit_message
from app.services.llm.listing import valid_slug
from app.services.llm.service import LlmService
from app.services.llm.usage_limit import UNKNOWN_RESET_HOLD, LimitInfo, UsageLimitState
from app.services.secrets_service import SecretsService
from app.templating import render

logger = logging.getLogger(__name__)

router = APIRouter()

PANEL = "settings/_models.html"
NOTICE = "partials/_model_notice.html"
TAB_URL = "/settings?tab=models"
NO_STORE = {"Cache-Control": "no-store"}
VISION_PROBE_LABELS = {"passed": "Passed", "failed": "Failed", "unknown": "Not tested"}
NOTICE_CHANGED = "model-notice-changed"
TOOL_RESULT_TEXT = {
    "passed": "Tool calling works.",
    "failed": "It did not make the forced tool call, so tool calling is marked unsupported.",
    "unknown": "The tool calling test was inconclusive.",
}


# Lifecycle.


async def on_startup(app: FastAPI) -> None:
    service = LlmService(app.state.session_factory, app.state.secrets_service)
    app.state.llm_service = service
    await service.start()


async def on_shutdown(app: FastAPI) -> None:
    service: LlmService | None = getattr(app.state, "llm_service", None)
    if service is not None:
        await service.stop()


def get_llm_service(request: Request) -> LlmService:
    return request.app.state.llm_service  # type: ignore[no-any-return]


# Helpers.


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _tri(value: bool | None) -> str:
    return "unknown" if value is None else ("yes" if value else "no")


def _note(text: str | None) -> str | None:
    """A stored note or status message, with the plan's usage-limit text replaced.

    Rows written before the mapping (or by a path that missed it) may hold
    the upstream sentence, which is addressed to a developer.
    """
    return limit_message(text) or text


def _limit_error(status: selection.RefreshStatus | None, now: datetime | None = None) -> bool:
    """Whether the last model-list refresh failed on the plan's usage limit, recently.

    The stored status stays until the next refresh, so it only counts for as
    long as a limit without a reset time holds (UNKNOWN_RESET_HOLD): an old
    failure must not keep the badge at "Limit reached" after the plan reset.
    """
    if status is None or status.ok or limit_message(status.message) is None:
        return False
    at = status.at if status.at.tzinfo is not None else status.at.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - at < UNKNOWN_RESET_HOLD


def _model_view(row: Any, default_slug: str | None) -> dict[str, Any]:
    return {
        "slug": row.slug,
        "display_name": row.display_name,
        "listed": row.listed,
        "is_default": row.slug == default_slug,
        "tools": _tri(row.supports_tools),
        "vision": _tri(row.supports_vision),
        "reasoning": _tri(row.supports_reasoning),
        "context_length": row.context_length,
        "capability_source": row.capability_source,
        "vision_probe": row.vision_probe,
        "vision_probe_label": VISION_PROBE_LABELS.get(row.vision_probe, row.vision_probe),
        "effective_vision": row.effective_vision,
        "probed_at": row.probed_at,
        "probe_note": _note(row.probe_note),
        "last_test_ok": row.last_test_ok,
        "last_test_at": row.last_test_at,
        "last_test_latency_ms": row.last_test_latency_ms,
        "last_test_note": _note(row.last_test_note),
        "first_seen": row.first_seen,
    }


async def _availability(service: LlmService) -> dict[str, bool]:
    return {p.name: await p.available() for p in service.registry.providers}


def _limits(service: LlmService) -> dict[str, LimitInfo]:
    """Providers whose usage limit is in force now (the plan's, as the last requests saw it)."""
    found: dict[str, LimitInfo] = {}
    for provider in service.registry.providers:
        state = getattr(provider, "usage_limit", None)
        info = state.active() if isinstance(state, UsageLimitState) else None
        if info is not None:
            found[provider.name] = info
    return found


def _panel_context(
    db: Session,
    secrets: SecretsService,
    availability: dict[str, bool],
    *,
    key_error: str | None = None,
    limits: dict[str, LimitInfo] | None = None,
) -> dict[str, Any]:
    defaults = selection.defaults(db)
    statuses = selection.refresh_status(db)
    overrides = selection.overrides(db)
    notices = selection.notices(db)
    active = next((name for name in PROVIDER_NAMES if availability.get(name)), None)
    providers = []
    for name in PROVIDER_NAMES:
        default = defaults.get(name)
        rows = models_repo.list_for(db, name)
        status = statuses.get(name)
        listed = {r.slug for r in rows if r.listed}
        providers.append(
            {
                "name": name,
                "label": PROVIDER_LABELS[name],
                "available": availability.get(name, False),
                "limit": (limits or {}).get(name),
                # The last refresh failed on the usage limit: never "Ready".
                "limit_error": _limit_error(status),
                "status_message": _note(status.message) if status is not None else None,
                "active": name == active,
                "default": default,
                "status": status,
                # Slugs the last refresh saw for the first time, still listed.
                "new_slugs": [s for s in (status.new_slugs if status else []) if s in listed],
                "notice": notices.get(name),
                "models": [_model_view(r, default.slug if default else None) for r in rows],
                "listed_slugs": [r.slug for r in rows if r.listed],
            }
        )
    active_view = next((p for p in providers if p["active"]), None)
    return {
        "providers": providers,
        "active": active_view,
        "roles": [
            {"name": role, "label": ROLE_LABELS[role], "override": overrides.get(role)}
            for role in ROLES
        ],
        # Fingerprint and timestamps only. Never the key.
        "openai_key_info": openai_key.key_info(db, secrets),
        "limit_fallback": selection.limit_fallback(db),
        "key_error": key_error,
        "notices": [notices[name] for name in PROVIDER_NAMES if name in notices],
        "provider_labels": PROVIDER_LABELS,
    }


async def _respond(
    request: Request,
    db: Session,
    secrets: SecretsService,
    service: LlmService,
    *,
    message: str | None = None,
    level: str = "success",
    status_code: int = 200,
    key_error: str | None = None,
    notice_changed: bool = False,
) -> Response:
    """The re-rendered panel for HTMX, or a redirect with a flash for plain forms."""
    if not _is_htmx(request):
        if message:
            flash(request.session, message, level)  # type: ignore[arg-type]
        return RedirectResponse(TAB_URL, status_code=303)
    context = _panel_context(
        db, secrets, await _availability(service), key_error=key_error, limits=_limits(service)
    )
    context["oob_messages"] = [{"level": level, "message": message}] if message else []
    headers = dict(NO_STORE)
    if notice_changed:
        headers["HX-Trigger"] = NOTICE_CHANGED
    return render(request, PANEL, context, status_code=status_code, headers=headers)


def _provider_or_active(value: str, availability: dict[str, bool]) -> str:
    if value in PROVIDER_NAMES:
        return value
    return next((n for n in PROVIDER_NAMES if availability.get(n)), PROVIDER_PLAN)


# Panel.


@router.get("/settings/models", response_class=HTMLResponse)
async def models_panel(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    context = _panel_context(db, secrets, await _availability(service), limits=_limits(service))
    return render(request, PANEL, context, headers=NO_STORE)


@router.post("/settings/models/refresh")
async def refresh_models(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    results = await service.refresh_all()
    done = [r for r in results if r.ok]
    failed = [r for r in results if not r.ok and not r.skipped]
    if done:
        parts = [f"{PROVIDER_LABELS[r.provider]}: {r.count} models" for r in done]
        new = [slug for r in done for slug in r.new_slugs]
        message = "Model list refreshed (" + "; ".join(parts) + ")."
        if new:
            message += " New: " + ", ".join(new) + "."
        level = "warning" if failed or any(r.warning for r in done) else "success"
    elif failed:
        message = " ".join(r.message or "Refresh failed." for r in failed)
        level = "error"
    else:
        message = "No provider is set up. Sign in with ChatGPT or add an OpenAI API key first."
        level = "warning"
    db.expire_all()
    return await _respond(
        request, db, secrets, service, message=message, level=level, notice_changed=True
    )


@router.post("/settings/models/default")
async def choose_default(
    request: Request,
    provider: str = Form(""),
    slug: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    row = models_repo.get(db, provider, slug) if provider in PROVIDER_NAMES else None
    if row is None or not row.listed:
        return await _respond(
            request,
            db,
            secrets,
            service,
            message="That model is not in the current list.",
            level="error",
            status_code=400,
        )
    selection.set_default(db, provider, slug, auto=False)
    current = selection.notice(db, provider)
    if current is not None and current.slug == slug:
        selection.clear_notice(db, provider)
    db.commit()
    logger.info("Default model for %s set to %s", provider, slug)
    return await _respond(
        request,
        db,
        secrets,
        service,
        message=f"{row.display_name} is now the default model.",
        notice_changed=True,
    )


@router.post("/settings/models/limit-fallback")
async def set_limit_fallback(
    request: Request,
    enabled: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    """Use the OpenAI API key while the ChatGPT plan's usage limit is in force (opt-in)."""
    on = enabled.strip().lower() in ("1", "on", "true", "yes")
    selection.set_limit_fallback(db, on)
    db.commit()
    logger.info("API key use during a plan usage limit turned %s", "on" if on else "off")
    message = (
        "Your OpenAI API key will be used while the ChatGPT plan's usage limit is in force."
        if on
        else "The OpenAI API key will not be used for a plan usage limit."
    )
    return await _respond(request, db, secrets, service, message=message)


async def _override_input(request: Request) -> tuple[str, str | None, str]:
    """(role, slug or None, provider) from a JSON or form body."""
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = json.loads(await request.body())
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return "", None, ""
        slug = data.get("slug")
        return (
            str(data.get("role") or ""),
            slug if isinstance(slug, str) and slug else None,
            str(data.get("provider") or ""),
        )
    form = await request.form()
    slug_value = str(form.get("slug") or "").strip()
    return str(form.get("role") or ""), slug_value or None, str(form.get("provider") or "")


@router.post("/settings/models/override")
async def set_override(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    wants_json = request.headers.get("content-type", "").startswith("application/json")
    role, slug, provider_value = await _override_input(request)
    provider = _provider_or_active(provider_value, await _availability(service))
    error: str | None = None
    if role not in ROLES:
        error = "Unknown agent role."
    elif slug is not None:
        row = models_repo.get(db, provider, slug) if valid_slug(slug) else None
        if row is None or not row.listed:
            error = "That model is not in the current list."
    if error is not None:
        if wants_json:
            return JSONResponse({"ok": False, "error": error}, status_code=400)
        return await _respond(
            request, db, secrets, service, message=error, level="error", status_code=400
        )
    selection.set_override(db, role, provider, slug)
    db.commit()
    label = ROLE_LABELS[role]
    message = f"{label} now uses {slug}." if slug else f"{label} now uses the default model."
    if wants_json:
        return JSONResponse({"ok": True, "role": role, "provider": provider, "slug": slug})
    return await _respond(request, db, secrets, service, message=message)


@router.post("/settings/models/{slug}/test")
async def test_model(
    request: Request,
    slug: str,
    provider: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    name = _provider_or_active(provider, await _availability(service))
    try:
        outcome = await service.test(name, slug)
    except LLMError as exc:
        # 400, not 404: the htmx config only swaps 2xx, 3xx and 400.
        return await _respond(
            request, db, secrets, service, message=str(exc), level="error", status_code=400
        )
    db.expire_all()
    if outcome.ok:
        message = f"{slug} answered in {outcome.latency_ms} ms: {outcome.first_words}"
        level = "success"
        if outcome.tools is not None:
            message += " " + TOOL_RESULT_TEXT.get(outcome.tools, "")
            if outcome.tools != "passed":
                level = "warning"
    else:
        message = f"{slug} test failed: {outcome.error or 'no answer'}"
        level = "error"
    return await _respond(request, db, secrets, service, message=message, level=level)


@router.post("/settings/models/{slug}/probe-image")
async def probe_image(
    request: Request,
    slug: str,
    provider: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    name = _provider_or_active(provider, await _availability(service))
    try:
        outcome = await service.probe(name, slug)
    except LLMError as exc:
        return await _respond(
            request, db, secrets, service, message=str(exc), level="error", status_code=400
        )
    db.expire_all()
    if outcome.result == "passed":
        message, level = f"{slug} read the test image correctly. Images are enabled.", "success"
    elif outcome.result == "failed":
        message = f"{slug} did not pass the image test"
        message += f" ({outcome.error})." if outcome.error else "."
        level = "warning"
    else:
        message = f"Image support of {slug} is still unknown: {outcome.error or 'no answer'}"
        level = "error"
    return await _respond(request, db, secrets, service, message=message, level=level)


# OpenAI API key.


@router.post("/settings/openai-key")
async def save_openai_key(
    request: Request,
    api_key: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    value = api_key.strip()
    # The value is never included in a message, a log line or a response.
    error = openai_key.validate_key(value)
    if error is None:
        try:
            openai_key.save_key(db, secrets, value)
        except ValueError:
            db.rollback()
            error = "The API key could not be stored. Check the value and try again."
    if error is not None:
        return await _respond(
            request,
            db,
            secrets,
            service,
            message="OpenAI API key not saved.",
            level="error",
            status_code=400,
            key_error=error,
        )
    # Load the key's model list now instead of at the next daily refresh.
    refreshing = service.request_refresh(PROVIDER_KEY)
    message = "OpenAI API key saved."
    message += (
        " Its model list is loading; it appears here in a moment."
        if refreshing
        else " Use Refresh models to load its model list."
    )
    return await _respond(request, db, secrets, service, message=message)


async def _delete_key(
    request: Request, db: Session, secrets: SecretsService, service: LlmService
) -> Response:
    deleted = openai_key.delete_key(db, secrets)
    message, level = (
        ("OpenAI API key deleted.", "success") if deleted else ("No API key was stored.", "info")
    )
    return await _respond(request, db, secrets, service, message=message, level=level)


@router.delete("/settings/openai-key")
async def delete_openai_key(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    return await _delete_key(request, db, secrets, service)


@router.post("/settings/openai-key/delete")
async def delete_openai_key_form(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    secrets: SecretsService = Depends(get_secrets_service),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    return await _delete_key(request, db, secrets, service)


# Notice.


async def _active_name(service: LlmService) -> str | None:
    availability = await _availability(service)
    return next((name for name in PROVIDER_NAMES if availability.get(name)), None)


async def _notice_response(request: Request, db: Session, service: LlmService) -> HTMLResponse:
    """The banner: only the notice of the provider the agents use now.

    Other providers' notices are shown in the Models tab, where switching
    them is clearly about that provider.
    """
    active = await _active_name(service)
    notice = selection.notice(db, active) if active is not None else None
    return render(request, NOTICE, {"notice": notice}, headers=NO_STORE)


@router.get("/settings/models/notice", response_class=HTMLResponse)
async def model_notice(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: LlmService = Depends(get_llm_service),
) -> HTMLResponse:
    return await _notice_response(request, db, service)


async def _notice_provider(provider: str, service: LlmService) -> str | None:
    if provider in PROVIDER_NAMES:
        return provider
    return await _active_name(service)


@router.post("/settings/models/notice/switch")
async def switch_to_noticed(
    request: Request,
    provider: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    name = await _notice_provider(provider, service)
    current = selection.notice(db, name) if name is not None else None
    message, level = "There is no pending model notice.", "info"
    if current is not None:
        row = models_repo.get(db, current.provider, current.slug)
        if row is not None and row.listed:
            selection.set_default(db, current.provider, current.slug, auto=False)
            message, level = f"Switched the default model to {row.display_name}.", "success"
            logger.info("Default model for %s switched to %s", current.provider, current.slug)
        else:
            message, level = "That model is no longer listed.", "warning"
        selection.clear_notice(db, current.provider)
        db.commit()
    if _is_htmx(request):
        response = await _notice_response(request, db, service)
        response.headers["HX-Trigger"] = "models-changed"
        return response
    flash(request.session, message, level)  # type: ignore[arg-type]
    return RedirectResponse(TAB_URL, status_code=303)


@router.post("/settings/models/notice/dismiss")
async def dismiss_notice(
    request: Request,
    provider: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: LlmService = Depends(get_llm_service),
) -> Response:
    name = await _notice_provider(provider, service)
    if name is not None:
        selection.clear_notice(db, name)
        db.commit()
    if _is_htmx(request):
        response = await _notice_response(request, db, service)
        response.headers["HX-Trigger"] = "models-changed"
        return response
    return RedirectResponse(TAB_URL, status_code=303)
