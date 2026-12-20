"""Sign-out: revoke the refresh token at the issuer, then clear the tokens.

The revocation endpoint is read from the issuer's OpenID configuration and is
used only when it shares the issuer's origin, so a tampered configuration
cannot make the app post the refresh token anywhere else. The tokens are
cleared whether or not the issuer confirms, and the result says which.

:func:`revoke_token` is also used by the sign-in flow for tokens it received
but will not keep.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.custody import Custody
from app.services.llm.oauth.http import new_client, request
from app.services.llm.oauth.record import Record
from app.services.llm.oauth.store import Vault

logger = logging.getLogger(__name__)

RETRY_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class SignOut:
    """What a sign-out did."""

    removed: bool
    revoked: bool
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"removed": self.removed, "revoked": self.revoked, "message": self.message}


def origin_of(url: str) -> tuple[str, str, int | None] | None:
    try:
        parts = urlsplit(url)
        port = parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    except ValueError:
        return None
    if parts.username or parts.password:
        return None
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


async def revocation_endpoint(client: httpx.AsyncClient) -> str | None:
    """The same-origin revocation endpoint, or None when it cannot be trusted."""
    status, body = await request(client, "GET", constants.openid_configuration_endpoint())
    endpoint = body.get("revocation_endpoint")
    if (
        status != 200
        or body.get("issuer") != constants.issuer()
        or not isinstance(endpoint, str)
        or origin_of(endpoint) is None
        or origin_of(endpoint) != origin_of(constants.issuer())
    ):
        logger.warning("The ChatGPT revocation endpoint was missing or not on the issuer origin")
        return None
    return endpoint


async def revoke(client: httpx.AsyncClient, vault: Vault, record: Record) -> bool:
    """Revoke the record's refresh token; True only when the issuer confirmed it."""
    if record.tokens is None or not record.tokens.refresh:
        return True
    return await revoke_token(client, vault, record.client_id, record.tokens.refresh)


async def revoke_token(
    client: httpx.AsyncClient, vault: Vault, client_id: str, refresh: str
) -> bool:
    """Revoke one refresh token at the same-origin endpoint; best effort.

    Also used for tokens a sign-in received but did not keep (a refused
    account, a cancelled or failed commit), so no live grant is left behind
    that this app could never revoke. The token's digest is remembered as
    spent first, so it is never presented again.

    Returns:
        True only when the issuer confirmed the revocation.
    """
    vault.spent.add(refresh)
    try:
        endpoint = await revocation_endpoint(client)
    except errors.OAuthError:
        return False
    if endpoint is None:
        return False
    for attempt in range(2):
        try:
            status, _body = await request(
                client,
                "POST",
                endpoint,
                data={
                    "token": refresh,
                    "token_type_hint": "refresh_token",
                    "client_id": client_id,
                },
            )
        except errors.OAuthError:
            status = None
        if status == 200:
            return True
        if status is not None and status < 500:
            return False
        if attempt == 0:
            await asyncio.sleep(RETRY_SECONDS)
    return False


async def sign_out(
    vault: Vault,
    custody: Custody,
    *,
    forget_account: bool,
    transport: httpx.AsyncBaseTransport | None = None,
) -> SignOut:
    """Revoke and clear; with ``forget_account`` the registration and account go too.

    Keeping the registration lets the next sign-in reuse the issued client id
    and pins it to the same account; forgetting it lets any account sign in.
    Runs on the custody loop, under the record mutex.
    """
    async with custody.mutex(), vault.exclusive():
        stored = vault.latest()
        record = stored.record
        if record is None:
            if stored.foreign:
                # Another issuer's tokens never leave this process: no revocation.
                if forget_account:
                    vault.persist(None)
                    return SignOut(removed=True, revoked=False, message=errors.ACCOUNT_FORGOTTEN)
                return SignOut(removed=False, revoked=True, message=errors.NOTHING_TO_SIGN_OUT)
            if stored.unreadable or forget_account:
                vault.persist(None)
                if stored.unreadable:
                    return SignOut(removed=True, revoked=False, message=errors.NOT_REVOKED)
                return SignOut(removed=False, revoked=True, message=errors.NOTHING_TO_SIGN_OUT)
            return SignOut(removed=False, revoked=True, message=errors.NOTHING_TO_SIGN_OUT)
        if record.tokens is None and not forget_account:
            return SignOut(removed=False, revoked=True, message=errors.NOTHING_TO_SIGN_OUT)
        async with new_client(transport) as client:
            revoked = await revoke(client, vault, record)
        vault.persist(None if forget_account else record.without_tokens())
    if record.tokens is None:
        message = errors.ACCOUNT_FORGOTTEN
    else:
        message = errors.REVOKED if revoked else errors.NOT_REVOKED
    outcome = "confirmed" if revoked else "not confirmed"
    logger.info("ChatGPT signed out; remote revocation %s", outcome)
    return SignOut(removed=True, revoked=revoked, message=message)
