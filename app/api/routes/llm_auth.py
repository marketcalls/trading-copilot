"""Sign in with ChatGPT on the Settings page.

Routes (all behind login; the unsafe ones behind CSRF like every POST):
    POST /settings/chatgpt/login       start a sign-in; JSON ``{authorize_url}``
    GET  /settings/chatgpt/status      the panel (HTMX) or JSON (``Accept: application/json``);
                                       ``?part=state`` is the small polled state region
    POST /settings/chatgpt/cancel      stop a waiting sign-in
    POST /settings/chatgpt/disconnect  sign out (revoke and clear); ``forget_account=1``
                                       also removes the saved account

The login route answers only a loopback peer that sent no forwarding header:
the browser must reach this computer's 127.0.0.1 callback listener, and a
proxy would make a remote browser look local. The authorize URL is checked
here before it is returned, and checked again by static/js/chatgpt-signin.js
before ``window.open``.

What reaches the browser: the login response necessarily carries the
authorize URL, which holds this sign-in's state, nonce and PKCE code
challenge (never the verifier). It goes only to the local browser that
started the sign-in (loopback peer, ``Cache-Control: no-store``) and must not
be logged or cached. No other response, no template and no log line ever
carries a token, a code, the state or the nonce; status carries booleans, a
masked email, a fingerprint and the expiry only.

While a sign-in waits, the panel polls only its small state region
(``?part=state``), so the buttons keep keyboard focus. When the state leaves
"waiting", that poll answers with the whole panel (``HX-Retarget`` and
``HX-Reswap``) plus an out-of-band update of a live region outside the panel,
so a screen reader announces the outcome.

The process-wide sign-in service is configured by this module's startup hook.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.responses import Response

from app.api.deps import get_current_user
from app.core.flash import flash
from app.db.models import User
from app.services.llm import oauth
from app.services.llm.oauth import constants, errors
from app.templating import render, templates

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}
PANEL_TEMPLATE = "settings/_chatgpt.html"
STATE_TEMPLATE = "settings/_chatgpt_state.html"


async def on_startup(app: FastAPI) -> None:
    oauth.configure(app.state.session_factory, app.state.secrets_service)


async def on_shutdown(app: FastAPI) -> None:
    oauth.shutdown()


def panel_context() -> dict[str, Any]:
    """What the ChatGPT panel needs; also used by the full Settings page."""
    test_issuer = constants.issuer() if constants.is_test_issuer() else None
    return {"chatgpt": oauth.status(), "chatgpt_test_issuer": test_issuer}


# The Settings page includes the panel without knowing about this module.
templates.env.globals["chatgpt_panel_context"] = panel_context


def loopback_refusal(request: Request) -> str | None:
    """Why this request may not start a sign-in, or None when it may."""
    if any(request.headers.get(name) is not None for name in constants.FORWARDING_HEADERS):
        return errors.LOOPBACK_ONLY
    peer = request.client.host if request.client is not None else ""
    try:
        address = ipaddress.ip_address(peer.strip())
    except ValueError:
        return errors.LOOPBACK_ONLY
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return None if address.is_loopback else errors.LOOPBACK_ONLY


def valid_authorize_url(url: str) -> bool:
    """The URL is the issuer's authorize page with PKCE S256, the direct scope and a
    single loopback callback; nothing else is ever handed to the browser."""
    try:
        parts = urlsplit(url)
        expected = urlsplit(constants.authorize_endpoint())
        params = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    if (
        parts.scheme != expected.scheme
        or parts.netloc != expected.netloc
        or parts.path != expected.path
        or parts.username
        or parts.password
        or parts.fragment
    ):
        return False
    if any(len(values) != 1 for values in params.values()):
        return False
    single = {name: values[0] for name, values in params.items()}
    if single.get("code_challenge_method") != "S256" or not single.get("code_challenge"):
        return False
    if constants.DIRECT_SCOPE not in single.get("scope", "").split():
        return False
    if not single.get("state") or not single.get("nonce"):
        return False
    try:
        callback = urlsplit(single.get("redirect_uri", ""))
        port = callback.port
    except ValueError:
        return False
    return (
        callback.scheme == "http"
        and callback.hostname == constants.CALLBACK_HOST
        and port is not None
        and callback.path == constants.CALLBACK_PATH
        and not callback.query
        and not callback.username
        and not callback.password
    )


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _panel(request: Request, *, message: str | None = None, level: str = "success") -> HTMLResponse:
    context = panel_context()
    context["oob_messages"] = [{"level": level, "message": message}] if message else []
    return render(request, PANEL_TEMPLATE, context, headers=NO_STORE)


def _state_poll(request: Request) -> HTMLResponse:
    """The polled state region; the whole panel once the sign-in stopped waiting."""
    context = panel_context()
    if context["chatgpt"]["login"]["state"] == "waiting":
        return render(request, STATE_TEMPLATE, context, headers=NO_STORE)
    context["oob_messages"] = []
    context["announce"] = True
    headers = {**NO_STORE, "HX-Retarget": "#chatgpt-panel", "HX-Reswap": "outerHTML"}
    return render(request, PANEL_TEMPLATE, context, headers=headers)


@router.post("/settings/chatgpt/login")
def chatgpt_login(request: Request, user: User = Depends(get_current_user)) -> Response:
    refusal = loopback_refusal(request)
    if refusal is not None:
        logger.warning("Sign in with ChatGPT refused for a non-loopback or proxied request")
        return JSONResponse({"error": refusal}, status_code=403, headers=NO_STORE)
    try:
        url = oauth.start_sign_in()
    except oauth.OAuthError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503, headers=NO_STORE)
    if not valid_authorize_url(url):
        # Defence in depth: the service builds the URL, but a URL that fails
        # this check is never handed to the browser.
        oauth.cancel()
        logger.error("The ChatGPT authorize URL failed validation; the sign-in was cancelled")
        return JSONResponse({"error": errors.START_FAILED}, status_code=500, headers=NO_STORE)
    return JSONResponse({"authorize_url": url}, headers=NO_STORE)


@router.get("/settings/chatgpt/status")
def chatgpt_status(
    request: Request, part: str = "", user: User = Depends(get_current_user)
) -> Response:
    if _wants_json(request) and not _is_htmx(request):
        return JSONResponse(oauth.status(), headers=NO_STORE)
    if part == "state" and _is_htmx(request):
        return _state_poll(request)
    return _panel(request)


@router.post("/settings/chatgpt/cancel")
def chatgpt_cancel(request: Request, user: User = Depends(get_current_user)) -> Response:
    cancelled = oauth.cancel()
    if _wants_json(request) and not _is_htmx(request):
        return JSONResponse({"cancelled": cancelled, "status": oauth.status()}, headers=NO_STORE)
    if _is_htmx(request):
        return _panel(request)
    return RedirectResponse("/settings?tab=secrets", status_code=303)


@router.post("/settings/chatgpt/disconnect")
def chatgpt_disconnect(
    request: Request,
    forget_account: str = Form(""),
    user: User = Depends(get_current_user),
) -> Response:
    try:
        result = oauth.disconnect(forget_account=forget_account == "1")
        message, level = result.message, ("success" if result.revoked else "warning")
    except oauth.OAuthError as exc:
        message, level = str(exc), "error"
    if _wants_json(request) and not _is_htmx(request):
        status_code = 200 if level != "error" else 503
        return JSONResponse(
            {"message": message, "status": oauth.status()},
            status_code=status_code,
            headers=NO_STORE,
        )
    if _is_htmx(request):
        return _panel(request, message=message, level=level)
    flash(request.session, message, level)  # type: ignore[arg-type]
    return RedirectResponse("/settings?tab=secrets", status_code=303)
