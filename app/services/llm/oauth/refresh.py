"""Lazy, single-flight renewal of the plan access token.

A caller gets the saved access token while more than 60 s of it remain.
Otherwise exactly one refresh runs on the custody loop however many callers
need it, and every caller waits for that one. Before the rotating refresh
token is spent the row is read again (another process may have rotated it)
and the token's digest is remembered; the issuer's keys are fetched first, so
a key outage cannot lose the sign-in. A successor ID token must name the same
account. Terminal error codes clear the tokens, unless the row meanwhile holds
a newer sign-in (compare-and-clear).

Across processes on one data dir, the whole read-spend-write holds the vault's
file lock, and the clear is a compare-and-swap on the row, so a process that
lost a rotation race can never wipe the winner's freshly saved tokens.

The logic follows OpenAlgo's services/agent/chatgpt_oauth.py (AGPL-3.0),
re-written for asyncio.
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time

import httpx

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.custody import Custody
from app.services.llm.oauth.http import error_code, new_client, request
from app.services.llm.oauth.record import Record
from app.services.llm.oauth.store import Stored, Vault
from app.services.llm.oauth.tokens import fetch_jwks, parse_token_set, verify_id_token

logger = logging.getLogger(__name__)

REFRESH_WAIT_SECONDS = 50.0


def usable_access(stored: Stored, *, now: float | None = None) -> str | None:
    """The saved access token when it has more than the margin left, else None.

    Raises:
        OAuthError: When there is no usable sign-in at all.
    """
    if stored.foreign:
        raise errors.OAuthError(errors.FOREIGN_ISSUER)
    tokens = stored.record.tokens if stored.record is not None else None
    if tokens is None:
        raise errors.OAuthError(errors.UNREADABLE if stored.unreadable else errors.SIGN_IN)
    if not tokens.plan_allowed:
        raise errors.OAuthError(errors.CONSENT)
    current = time.time() if now is None else now
    if tokens.expires_at > current + constants.ACCESS_TOKEN_MARGIN_SECONDS:
        return tokens.access
    return None


class Refresher:
    def __init__(
        self,
        vault: Vault,
        custody: Custody,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._vault = vault
        self._custody = custody
        self._transport = transport
        self._lock = threading.Lock()
        self._inflight: concurrent.futures.Future[str] | None = None
        self.refresh_count = 0

    def shared_refresh(self) -> concurrent.futures.Future[str]:
        """The refresh in flight, or a new one (single flight)."""
        with self._lock:
            job = self._inflight
            if job is not None and not job.done():
                return job
            job = self._inflight = self._custody.submit(self._refresh())
        return job

    async def _refresh(self) -> str:
        try:
            async with self._custody.mutex(), self._vault.exclusive():
                return await self._refresh_locked()
        except errors.OAuthError:
            raise
        except Exception:
            logger.exception("Renewing ChatGPT access failed unexpectedly")
            raise errors.OAuthError(errors.UNEXPECTED) from None

    async def _refresh_locked(self) -> str:
        stored = self._vault.latest()
        access = usable_access(stored)
        if access is not None:
            return access
        record = stored.record
        if record is None or record.tokens is None:
            raise errors.OAuthError(errors.SIGN_IN)
        tokens = record.tokens
        now = time.time()
        if tokens.earliest_refresh_at is not None and tokens.earliest_refresh_at > now:
            if tokens.expires_at > now:
                return tokens.access
            raise errors.OAuthError(errors.RENEW_NOT_YET)

        spent = tokens.refresh
        async with new_client(self._transport) as client:
            keys = await fetch_jwks(client)
            self._vault.spent.add(spent)
            self.refresh_count += 1
            status, body = await request(
                client,
                "POST",
                constants.token_endpoint(),
                data={
                    "grant_type": "refresh_token",
                    "client_id": record.client_id,
                    "refresh_token": spent,
                    "resource": constants.resource(),
                },
            )
        if status != 200:
            code = error_code(body)
            if code in constants.TERMINAL_REFRESH_ERRORS:
                newer = self._compare_and_clear(record, spent, errors.ENDED_REFUSED)
                if newer is not None:
                    return newer
                logger.warning("ChatGPT ended the saved sign-in; its tokens were cleared")
                raise errors.OAuthError(errors.SIGN_IN_AGAIN)
            if code == "invalid_client":
                raise errors.OAuthError(errors.REGISTRATION_REFUSED)
            logger.warning("Renewing ChatGPT access failed with status %s", status)
            raise errors.OAuthError(errors.RENEW_LATER)
        try:
            renewed = parse_token_set(body, previous=tokens)
            if body.get("id_token") is not None:
                identity = verify_id_token(keys, renewed.id_token, record.client_id, nonce=None)
                if identity.subject != record.subject:
                    raise errors.OAuthError(errors.UNVERIFIED)
        except errors.OAuthError:
            newer = self._compare_and_clear(record, spent, errors.ENDED_UNVERIFIED)
            if newer is not None:
                return newer
            logger.warning("ChatGPT's renewed sign-in could not be verified; tokens cleared")
            raise errors.OAuthError(errors.RENEW_UNVERIFIED) from None
        self._vault.keep(record.with_tokens(renewed))
        logger.info("ChatGPT plan access renewed")
        if not renewed.plan_allowed:
            raise errors.OAuthError(errors.CONSENT)
        return renewed.access

    def _compare_and_clear(self, record: Record, spent: str, ended: str) -> str | None:
        """Drop the tokens unless the row now holds a newer, unspent sign-in.

        The write is a compare-and-swap against the row just read, so a row
        another process changed in between is never overwritten; it is read
        again and judged once more instead.

        Returns:
            The newer sign-in's access token when another process renewed first.
        """
        for _attempt in range(2):
            try:
                row = self._vault.read_row()
            except errors.OAuthError:
                row = Stored(unreadable=True)
            newer = self._newer_access(row, spent)
            if newer is not None:
                return newer
            if row.unreadable or row.foreign:
                # Nothing trustworthy to compare against: forget the tokens in
                # memory only and leave the row as it is.
                self._vault.publish(record.without_tokens(ended))
                return None
            current = row.record
            if current is None:
                # Signed out or forgotten meanwhile; do not bring the row back.
                self._vault.publish(None)
                return None
            try:
                if self._vault.replace_if(current.without_tokens(ended), expected=current):
                    return None
            except errors.OAuthError:
                self._vault.publish(current.without_tokens(ended))
                logger.error("The cleared ChatGPT sign-in was not saved; cleared in memory only")
                return None
            logger.info(
                "The saved ChatGPT sign-in changed while it was being cleared; reading it again"
            )
        self._vault.publish(record.without_tokens(ended))
        return None

    def _newer_access(self, row: Stored, spent: str) -> str | None:
        """The access token of a newer sign-in another process saved, if any.

        Raises:
            OAuthError: CONSENT or RENEW_LATER when that newer sign-in is not usable now.
        """
        current = row.record
        newer = current.tokens if current is not None else None
        if (
            current is None
            or newer is None
            or not newer.refresh
            or newer.refresh == spent
            or newer.refresh in self._vault.spent
        ):
            return None
        self._vault.publish(current)
        logger.info("Another process renewed the ChatGPT sign-in first; using its renewal")
        if not newer.plan_allowed:
            raise errors.OAuthError(errors.CONSENT)
        if newer.expires_at > time.time():
            return newer.access
        raise errors.OAuthError(errors.RENEW_LATER)

    async def access_token(self) -> str:
        """The bearer for one request. Never store or log it.

        Raises:
            OAuthError: With the user's sentence when there is no usable sign-in.
        """
        stored = self._vault.cached()
        if stored is not None:
            access = usable_access(stored)
            if access is not None:
                return access
        return await self._custody.wait(self.shared_refresh(), REFRESH_WAIT_SECONDS)

    def access_token_sync(self) -> str:
        """:meth:`access_token` for code running on a plain thread."""
        stored = self._vault.cached()
        if stored is not None:
            access = usable_access(stored)
            if access is not None:
                return access
        return self._custody.wait_sync(self.shared_refresh(), REFRESH_WAIT_SECONDS)
