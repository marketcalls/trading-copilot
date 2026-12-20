"""Sign in with ChatGPT: run the copilot on the user's ChatGPT plan.

Public API (module functions over one process-wide service that the app's
startup hook configures with :func:`configure`):

* ``await get_access_token() -> str | None``: the bearer for one request to
  ``api_base()``; None when there is no usable sign-in. Raises
  :class:`TransientAuthError` when a sign-in exists but cannot renew right
  now, so a short outage is never mistaken for "not signed in". Use the token
  for that one request only; never store, log or show it.
* ``plan_ready() -> bool``: a sign-in with plan usage is saved (no network).
* ``add_sign_in_listener(callback)`` / ``remove_sign_in_listener(callback)``:
  ``callback()`` runs (on the listener thread) after each successful sign-in,
  so the model lists can refresh at once.
* ``await require_access_token() -> str`` and ``require_access_token_sync()``:
  the same, raising :class:`OAuthError` whose text is the user's sentence.
* ``status() -> dict``: booleans, a masked email, a fingerprint and the expiry.
* ``start_sign_in() -> str``: open the loopback listener, return the authorize URL.
* ``cancel()`` and ``disconnect(forget_account=False)``.
* ``api_base()``: where plan requests go (``https://api.openai.com/v1``; the
  synthetic issuer's ``/v1`` under the test override in ``constants``).

The record is sealed in the secrets table under ``oauth:chatgpt_plan``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.errors import OAuthError, TransientAuthError
from app.services.llm.oauth.revoke import SignOut
from app.services.llm.oauth.service import ChatGptAuth
from app.services.llm.oauth.store import RecordStore, SecretsRecordStore
from app.services.secrets_service import SecretsService

__all__ = [
    "ChatGptAuth",
    "OAuthError",
    "SignOut",
    "TransientAuthError",
    "add_sign_in_listener",
    "api_base",
    "cancel",
    "configure",
    "configure_with_store",
    "disconnect",
    "get_access_token",
    "get_service",
    "plan_ready",
    "remove_sign_in_listener",
    "require_access_token",
    "require_access_token_sync",
    "shutdown",
    "start_sign_in",
    "status",
]

logger = logging.getLogger(__name__)

_guard = threading.Lock()
_service: ChatGptAuth | None = None
_sign_in_listeners: list[Callable[[], None]] = []


def add_sign_in_listener(callback: Callable[[], None]) -> None:
    """Call ``callback()`` after every successful sign-in (any configured service)."""
    with _guard:
        if callback not in _sign_in_listeners:
            _sign_in_listeners.append(callback)


def remove_sign_in_listener(callback: Callable[[], None]) -> None:
    with _guard:
        if callback in _sign_in_listeners:
            _sign_in_listeners.remove(callback)


def _notify_signed_in() -> None:
    with _guard:
        listeners = list(_sign_in_listeners)
    for callback in listeners:
        try:
            callback()
        except Exception:
            logger.exception("A sign-in listener failed")


def configure(
    session_factory: sessionmaker[Session],
    secrets: SecretsService,
    *,
    preferred_port: int = constants.CALLBACK_PORT,
) -> ChatGptAuth:
    """Create the process-wide service over the secrets table (app startup)."""
    return configure_with_store(
        SecretsRecordStore(session_factory, secrets), preferred_port=preferred_port
    )


def configure_with_store(
    store: RecordStore,
    *,
    preferred_port: int = constants.CALLBACK_PORT,
    lifetime: float = constants.LOGIN_LIFETIME_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ChatGptAuth:
    """Create the process-wide service over any store (tests use this too)."""
    global _service
    service = ChatGptAuth(
        store,
        preferred_port=preferred_port,
        lifetime=lifetime,
        transport=transport,
        on_authorized=_notify_signed_in,
    )
    with _guard:
        previous, _service = _service, service
    if previous is not None:
        previous.close()
    return service


def shutdown() -> None:
    """Stop the listener and the custody loop (app shutdown)."""
    global _service
    with _guard:
        previous, _service = _service, None
    if previous is not None:
        previous.close()


def get_service() -> ChatGptAuth | None:
    with _guard:
        return _service


def _require() -> ChatGptAuth:
    service = get_service()
    if service is None:
        raise OAuthError(errors.NOT_CONFIGURED)
    return service


def api_base() -> str:
    """Where plan requests go: the provider layer's one answer.

    Delegates to :func:`app.services.llm.endpoints.api_base` so the two can
    never disagree (under ``COPILOT_TEST_OPENAI_API_BASE`` a test sends model
    requests to a fake while tokens are still issued for the issuer's ``/v1``,
    which stays :func:`constants.resource`).
    """
    from app.services.llm import endpoints

    return endpoints.api_base()


async def get_access_token() -> str | None:
    service = get_service()
    if service is None:
        return None
    return await service.get_access_token()


def plan_ready() -> bool:
    service = get_service()
    return service.plan_ready() if service is not None else False


async def require_access_token() -> str:
    return await _require().require_access_token()


def require_access_token_sync() -> str:
    return _require().require_access_token_sync()


def status() -> dict[str, Any]:
    service = get_service()
    if service is None:
        return {
            "configured": False,
            "connected": False,
            "signed_in": False,
            "account_saved": False,
            "plan_usage_allowed": False,
            "unreadable": False,
            "foreign": False,
            "ended": False,
            "email": None,
            "fingerprint": None,
            "expires_at": None,
            "expires_at_iso": None,
            "access_token_expired": False,
            "message": "",
            "login": {"state": "idle", "message": "", "started_at": None, "expires_at": None},
        }
    return service.status()


def start_sign_in() -> str:
    return _require().start_sign_in()


def cancel() -> bool:
    service = get_service()
    return service.cancel() if service is not None else False


def disconnect(*, forget_account: bool = False) -> SignOut:
    return _require().disconnect(forget_account=forget_account)
