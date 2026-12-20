"""The sign-in service: one object tying the vault, custody, flow and refresh together."""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.custody import Custody
from app.services.llm.oauth.flow import SignInManager
from app.services.llm.oauth.refresh import Refresher
from app.services.llm.oauth.revoke import SignOut, sign_out
from app.services.llm.oauth.store import RecordStore, Vault

logger = logging.getLogger(__name__)

SIGN_OUT_WAIT_SECONDS = 60.0


def mask_email(email: str | None) -> str | None:
    """``t***r@example.com``: enough to recognise the account, not to read it out."""
    if not email or "@" not in email:
        return None
    local, _, domain = email.rpartition("@")
    if not local or not domain:
        return None
    shown = local[0] + "***" + (local[-1] if len(local) > 2 else "")
    return f"{shown}@{domain}"


def client_fingerprint(client_id: str) -> str:
    """A short digest of the issued client id, to tell registrations apart."""
    return "#" + hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:8]


class ChatGptAuth:
    def __init__(
        self,
        store: RecordStore,
        *,
        preferred_port: int = constants.CALLBACK_PORT,
        lifetime: float = constants.LOGIN_LIFETIME_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        on_authorized: Callable[[], None] | None = None,
    ) -> None:
        self.vault = Vault(store)
        self.custody = Custody()
        self._transport = transport
        self.flow = SignInManager(
            self.vault,
            self.custody,
            preferred_port=preferred_port,
            lifetime=lifetime,
            transport=transport,
            on_authorized=on_authorized,
        )
        self.refresher = Refresher(self.vault, self.custody, transport=transport)

    async def get_access_token(self) -> str | None:
        """The plan bearer; None only when there is no usable sign-in.

        Raises:
            TransientAuthError: A sign-in exists but renewal failed for a
                reason that may pass (network, issuer outage, slow answer,
                storage). Callers must not treat this as "not signed in".
        """
        try:
            return await self.refresher.access_token()
        except errors.OAuthError as exc:
            if exc.transient:
                logger.warning("ChatGPT access is unavailable for now: %s", exc)
                raise errors.TransientAuthError(str(exc)) from None
            logger.info("No ChatGPT access token: %s", exc)
            return None

    def plan_ready(self) -> bool:
        """True while a sign-in with plan usage is saved (no network work).

        An access token that has expired still counts when a refresh token is
        there: it renews on the next request.
        """
        try:
            stored = self.vault.current()
        except errors.OAuthError:
            return False
        tokens = stored.record.tokens if stored.record is not None else None
        if tokens is None or not tokens.plan_allowed:
            return False
        return bool(tokens.refresh) or tokens.expires_at > time.time()

    async def require_access_token(self) -> str:
        return await self.refresher.access_token()

    def require_access_token_sync(self) -> str:
        return self.refresher.access_token_sync()

    def start_sign_in(self) -> str:
        return self.flow.start()

    def cancel(self) -> bool:
        return self.flow.cancel()

    def disconnect(self, *, forget_account: bool = False) -> SignOut:
        self.flow.cancel()
        result = self.custody.run_sync(
            sign_out(
                self.vault,
                self.custody,
                forget_account=forget_account,
                transport=self._transport,
            ),
            SIGN_OUT_WAIT_SECONDS,
        )
        self.flow.reset()
        return result

    def status(self) -> dict[str, Any]:
        """What the Settings panel shows: booleans, a masked email, a fingerprint, expiry.

        Never a token, a code, a state, the subject or the full email.
        """
        try:
            stored = self.vault.current()
            read_failed = False
        except errors.OAuthError:
            stored, read_failed = None, True
        record = stored.record if stored is not None else None
        tokens = record.tokens if record is not None else None
        now = time.time()
        signed_in = tokens is not None
        plan_allowed = bool(tokens and tokens.plan_allowed)
        expired = bool(tokens and tokens.expires_at <= now)
        connected = plan_allowed and bool(tokens and (tokens.refresh or not expired))
        unreadable = read_failed or bool(stored and stored.unreadable)
        foreign = bool(stored and stored.foreign)
        ended = record.ended if record is not None and tokens is None else None
        if connected:
            message = ""
        elif foreign:
            message = errors.FOREIGN_ISSUER
        elif unreadable:
            message = errors.UNREADABLE
        elif signed_in and not plan_allowed:
            message = errors.CONSENT
        elif signed_in:
            message = errors.SIGN_IN_AGAIN
        elif ended is not None:
            # The tokens were cleared by ChatGPT, not by a sign-out: say so.
            message = errors.ENDED_REASONS.get(ended, errors.SIGN_IN_AGAIN)
        else:
            message = errors.SIGN_IN
        expires_at = tokens.expires_at if tokens is not None else None
        return {
            "configured": True,
            "connected": connected,
            "signed_in": signed_in,
            "account_saved": record is not None,
            "plan_usage_allowed": plan_allowed,
            "unreadable": unreadable,
            "foreign": foreign,
            "ended": ended is not None,
            "email": mask_email(record.email) if record is not None else None,
            "fingerprint": client_fingerprint(record.client_id) if record is not None else None,
            "expires_at": expires_at,
            "expires_at_iso": (
                datetime.fromtimestamp(expires_at, UTC).isoformat(timespec="seconds")
                if expires_at is not None
                else None
            ),
            "access_token_expired": expired,
            "message": message,
            "login": self.flow.status().as_dict(),
        }

    def close(self) -> None:
        self.flow.cancel()
        self.custody.stop()
