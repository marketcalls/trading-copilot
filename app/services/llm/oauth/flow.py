"""One sign-in at a time: start, poll, cancel, and the code exchange.

States a status poll can see: ``idle``, ``waiting`` (the listener is open),
``authorized``, ``failed``, ``expired`` and ``cancelled``.

The exchange runs on the custody loop once the listener has accepted the
callback: the issuer's keys are fetched first, the code is exchanged with the
PKCE verifier, the reply is validated (Bearer, ``expires_in`` in (0, 86400],
a refresh token with the direct scope), the ID token is verified against the
nonce, and the record is committed under the record mutex only if the saved
sign-in did not change meanwhile and names the same account.

Starts are serialised: a new start cancels the previous flow (its listener
and callbacks) before binding, so two clicks or two tabs can never leave an
orphaned listener holding the port and accepting a callback after Cancel.
A flow that is no longer the current one never exchanges or commits.

When the issuer has already issued tokens but the sign-in refuses them
(another account, a sign-in that changed meanwhile, a cancel while the
exchange was in flight, an unverifiable ID token, a failed save), the
received refresh token is revoked at once, so no grant is left alive that
this app could never revoke.

Protocol facts and order follow OpenAlgo's services/agent/chatgpt_oauth.py
(AGPL-3.0), re-written for this app.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.custody import Custody
from app.services.llm.oauth.http import new_client, request
from app.services.llm.oauth.listener import CallbackListener
from app.services.llm.oauth.pkce import PkcePair
from app.services.llm.oauth.record import Record, is_issued_client_id, is_text
from app.services.llm.oauth.revoke import revoke_token
from app.services.llm.oauth.store import Vault
from app.services.llm.oauth.tokens import (
    fetch_jwks,
    parse_token_set,
    split_scopes,
    verify_id_token,
)

logger = logging.getLogger(__name__)

IDLE: Final = "idle"
WAITING: Final = "waiting"
AUTHORIZED: Final = "authorized"
FAILED: Final = "failed"
EXPIRED: Final = "expired"
CANCELLED: Final = "cancelled"
STATES: Final = (IDLE, WAITING, AUTHORIZED, FAILED, EXPIRED, CANCELLED)

COMMIT_WAIT_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class LoginStatus:
    """A snapshot for status polls. Never carries the authorize URL or a secret."""

    state: str = IDLE
    flow_id: str = ""
    message: str = ""
    started_at: float | None = None
    expires_at: float | None = None

    @property
    def waiting(self) -> bool:
        return self.state == WAITING

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "message": self.message,
            "started_at": self.started_at,
            "expires_at": self.expires_at,
        }


@dataclass(eq=False, slots=True)
class _Flow:
    """One sign-in in flight. Holds the PKCE secrets, so no field reaches a repr."""

    flow_id: str
    pkce: PkcePair = field(repr=False)
    redirect_uri: str
    client_id: str | None
    host_id: str
    previous: tuple[str, str] | None = field(repr=False)
    listener: CallbackListener | None = field(default=None, repr=False)
    cancelled: threading.Event = field(default_factory=threading.Event, repr=False)


def _identity_of(record: Record | None) -> tuple[str, str] | None:
    return None if record is None else (record.client_id, record.subject)


class SignInManager:
    def __init__(
        self,
        vault: Vault,
        custody: Custody,
        *,
        preferred_port: int = constants.CALLBACK_PORT,
        lifetime: float = constants.LOGIN_LIFETIME_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        on_authorized: Callable[[], None] | None = None,
    ) -> None:
        self._vault = vault
        self._custody = custody
        self._preferred_port = preferred_port
        self._lifetime = lifetime
        self._transport = transport
        self._on_authorized = on_authorized
        self._lock = threading.Lock()
        # Held for a whole start (cancel previous, bind, install) and by
        # cancel(), so starts and cancels never interleave. Re-entrant because
        # start() calls cancel().
        self._start_lock = threading.RLock()
        self._flow: _Flow | None = None
        self._status = LoginStatus()
        # The client id issued on a first registration whose exchange then
        # failed: the next attempt reuses it instead of registering again.
        self._retry_client_id: str | None = None

    def status(self) -> LoginStatus:
        with self._lock:
            return self._status

    def start(self) -> str:
        """Open the listener and return the authorize URL for the browser.

        A sign-in already waiting is cancelled first, so the newest click wins.
        The route runs in a thread pool, so two starts can really run at once;
        the start lock makes the cancel, the bind and the install one step.

        Raises:
            OAuthError: When the listener could not open, or a sign-in from
                another issuer is saved.
        """
        with self._start_lock:
            self.cancel()
            stored = self._vault.current()
            if stored.foreign:
                self._set_status(LoginStatus(state=FAILED, message=errors.FOREIGN_ISSUER))
                raise errors.OAuthError(errors.FOREIGN_ISSUER)
            record = stored.record
            with self._lock:
                retry = self._retry_client_id
            client_id = record.client_id if record is not None else retry
            host_id = self._vault.store.host_id()
            pkce = PkcePair.generate()
            flow = _Flow(
                flow_id=uuid.uuid4().hex,
                pkce=pkce,
                redirect_uri="",
                client_id=client_id,
                host_id=host_id,
                previous=_identity_of(record),
            )
            listener = CallbackListener(
                state=pkce.state,
                on_callback=lambda params: self._on_callback(flow, params),
                on_expire=lambda: self._finish(flow, EXPIRED, errors.EXPIRED),
                on_failure=lambda: self._finish(flow, FAILED, errors.LISTENER_FAILED),
                preferred_port=self._preferred_port,
                lifetime=self._lifetime,
            )
            try:
                port = listener.start()
            except errors.OAuthError as exc:
                self._set_status(LoginStatus(state=FAILED, message=str(exc)))
                raise
            flow.listener = listener
            flow.redirect_uri = f"http://{constants.CALLBACK_HOST}:{port}{constants.CALLBACK_PATH}"
            url = self._authorize_url(flow, record)
            now = time.time()
            with self._lock:
                self._flow = flow
                self._status = LoginStatus(
                    state=WAITING,
                    flow_id=flow.flow_id,
                    started_at=now,
                    expires_at=now + self._lifetime,
                )
        logger.info("Sign in with ChatGPT started; waiting on %s:%d", constants.CALLBACK_HOST, port)
        return url

    def _authorize_url(self, flow: _Flow, record: Record | None) -> str:
        params: dict[str, str] = {
            "client_id": flow.client_id or constants.DYNAMIC_CLIENT_ID,
            "ext_agent_host_id": flow.host_id,
        }
        # OpenAI (siwc sign-in page): agent_name_hint only on first
        # registration, login_hint only when reauthorizing an account.
        if flow.client_id is None:
            params["agent_name_hint"] = constants.AGENT_NAME_HINT
        elif record is not None and record.email:
            params["login_hint"] = record.email
        if record is not None and record.tokens is not None and not record.tokens.plan_allowed:
            params["prompt"] = "consent"
        params.update(
            {
                "response_type": "code",
                "redirect_uri": flow.redirect_uri,
                "scope": " ".join(constants.SCOPES),
                "resource": constants.resource(),
                "state": flow.pkce.state,
                "nonce": flow.pkce.nonce,
                "code_challenge_method": "S256",
                "code_challenge": flow.pkce.challenge,
            }
        )
        return f"{constants.authorize_endpoint()}?{urlencode(params)}"

    def cancel(self) -> bool:
        """Stop a waiting sign-in; True when one was waiting.

        Waits for a start in progress, so a cancel is never lost to a flow
        that was being installed at the same moment.
        """
        with self._start_lock:
            with self._lock:
                flow = self._flow
                if flow is None:
                    return False
                waiting = self._status.state == WAITING and self._status.flow_id == flow.flow_id
                flow.cancelled.set()
                self._flow = None
                if waiting:
                    self._status = replace(self._status, state=CANCELLED, message=errors.CANCELLED)
            if flow.listener is not None:
                flow.listener.cancel()
        if waiting:
            logger.info("Sign in with ChatGPT cancelled")
        return waiting

    def _is_current(self, flow: _Flow) -> bool:
        """True while ``flow`` is the installed, uncancelled sign-in."""
        with self._lock:
            return self._flow is flow and not flow.cancelled.is_set()

    def reset(self) -> None:
        """Forget the last outcome (after sign-out), unless a sign-in is waiting."""
        with self._lock:
            if self._status.state != WAITING:
                self._status = LoginStatus()

    def _set_status(self, status: LoginStatus) -> None:
        with self._lock:
            self._status = status

    def _finish(self, flow: _Flow, state: str, message: str) -> bool:
        with self._lock:
            if self._status.flow_id != flow.flow_id or self._status.state != WAITING:
                return False
            self._status = replace(self._status, state=state, message=message)
            if self._flow is flow:
                self._flow = None
        if state == EXPIRED:
            logger.info("Sign in with ChatGPT expired unanswered")
        return True

    def _on_callback(self, flow: _Flow, params: dict[str, str]) -> None:
        """Runs on the listener thread: complete on the custody loop and wait."""
        try:
            self._custody.run_sync(self._complete(flow, params), COMMIT_WAIT_SECONDS)
        except errors.OAuthError as exc:
            if str(exc) == errors.SLOW:
                flow.cancelled.set()
            self._finish(flow, FAILED, str(exc))
            logger.warning("Sign in with ChatGPT did not finish: %s", exc)

    async def _complete(self, flow: _Flow, params: dict[str, str]) -> None:
        try:
            plan_allowed = await self._exchange_and_commit(flow, params)
        except errors.OAuthError as exc:
            self._finish(flow, FAILED, str(exc))
            logger.warning("Sign in with ChatGPT did not finish: %s", exc)
            return
        except Exception:
            logger.exception("Sign in with ChatGPT failed unexpectedly")
            self._finish(flow, FAILED, errors.UNEXPECTED)
            return
        with self._lock:
            self._retry_client_id = None
        if plan_allowed:
            if self._finish(flow, AUTHORIZED, "") and self._on_authorized is not None:
                try:
                    self._on_authorized()
                except Exception:
                    logger.exception("A sign-in listener failed")
            logger.info("Sign in with ChatGPT finished; plan usage allowed")
        else:
            self._finish(flow, FAILED, errors.CONSENT)
            logger.info("Sign in with ChatGPT finished without plan usage")

    def _client_id_for(self, flow: _Flow, params: dict[str, str]) -> str:
        """The issued client id the callback names, checked against the saved one."""
        issued = params.get("client_id")
        if flow.client_id is None and is_issued_client_id(issued):
            with self._lock:
                self._retry_client_id = issued
        if "error" in params:
            raise errors.OAuthError(errors.NOT_APPROVED)
        if flow.client_id is not None:
            if issued is not None and issued != flow.client_id:
                if flow.previous is None:
                    with self._lock:
                        self._retry_client_id = None
                raise errors.OAuthError(errors.REGISTRATION_MISMATCH)
            return flow.client_id
        if is_issued_client_id(issued) and issued is not None:
            return issued
        raise errors.OAuthError(errors.REGISTRATION_INCOMPLETE)

    async def _exchange_and_commit(self, flow: _Flow, params: dict[str, str]) -> bool:
        client_id = self._client_id_for(flow, params)
        code = params.get("code")
        if not is_text(code, constants.MAX_CODE_CHARS) or code is None:
            raise errors.OAuthError(errors.INCOMPLETE)
        async with new_client(self._transport) as client:
            keys = await fetch_jwks(client)
            # A cancelled or replaced flow never spends its code.
            if not self._is_current(flow):
                raise errors.OAuthError(errors.CANCELLED)
            status, body = await request(
                client,
                "POST",
                constants.token_endpoint(),
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "code_verifier": flow.pkce.verifier,
                    "redirect_uri": flow.redirect_uri,
                    "resource": constants.resource(),
                },
            )
            if status != 200:
                logger.warning("The ChatGPT code exchange failed with status %s", status)
                raise errors.OAuthError(errors.EXCHANGE_FAILED)
            try:
                return await self._verify_and_commit(flow, client_id, params, keys, body)
            except BaseException:
                await self._revoke_unkept(client, client_id, body)
                raise

    async def _verify_and_commit(
        self,
        flow: _Flow,
        client_id: str,
        params: dict[str, str],
        keys: Any,
        body: dict[str, Any],
    ) -> bool:
        tokens = parse_token_set(
            body, require_id=True, fallback_scopes=split_scopes(params.get("scope"))
        )
        identity = verify_id_token(keys, tokens.id_token, client_id, nonce=flow.pkce.nonce)
        if flow.previous is not None and identity.subject != flow.previous[1]:
            raise errors.OAuthError(errors.DIFFERENT_ACCOUNT)

        async with self._custody.mutex(), self._vault.exclusive():
            stored = self._vault.latest()
            if stored.foreign or _identity_of(stored.record) != flow.previous:
                raise errors.OAuthError(errors.CHANGED_DURING)
            if not self._is_current(flow):
                raise errors.OAuthError(errors.CANCELLED)
            record = Record(
                client_id=client_id,
                subject=identity.subject,
                host_id=flow.host_id,
                email=identity.email,
                tokens=tokens,
                issuer=constants.issuer(),
            )
            self._vault.persist(record)
        return tokens.plan_allowed

    async def _revoke_unkept(
        self, client: httpx.AsyncClient, client_id: str, body: dict[str, Any]
    ) -> None:
        """Revoke a refresh token the issuer sent but this sign-in did not keep."""
        refresh = body.get("refresh_token")
        if not is_text(refresh) or not isinstance(refresh, str):
            return
        try:
            revoked = await revoke_token(client, self._vault, client_id, refresh)
        except Exception:
            logger.exception("Revoking an unkept ChatGPT sign-in failed unexpectedly")
            return
        outcome = "confirmed" if revoked else "not confirmed"
        logger.info("Revoked the tokens of a refused ChatGPT sign-in; revocation %s", outcome)
