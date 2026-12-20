"""Bounded HTTP calls to the issuer.

Bodies are read up to ``MAX_RESPONSE_BYTES`` so a misbehaving server cannot
exhaust memory, redirects are never followed (a token request must not be
replayed to another origin), and failures are logged by exception class
only, because an httpx message can quote a URL or a form body.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.services.llm.oauth import errors
from app.services.llm.oauth.constants import HTTP_TIMEOUT_SECONDS, MAX_RESPONSE_BYTES, USER_AGENT

logger = logging.getLogger(__name__)


class _OversizedError(Exception):
    pass


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """A client for the issuer. ``trust_env=False`` keeps proxies and netrc out of it."""
    return httpx.AsyncClient(
        timeout=HTTP_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        transport=transport,
    )


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """One bounded request.

    Returns:
        ``(status, body)``; ``body`` is ``{}`` unless the reply is a JSON object.

    Raises:
        OAuthError: When the request could not complete.
    """
    chunks: list[bytes] = []
    try:
        async with client.stream(method, url, data=data) as response:
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise _OversizedError
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise _OversizedError
                chunks.append(chunk)
            status = response.status_code
    except (httpx.HTTPError, _OversizedError, OSError) as exc:
        logger.warning("A ChatGPT sign-in request failed: %s", type(exc).__name__)
        raise errors.OAuthError(errors.UNREACHABLE) from None
    try:
        body = json.loads(b"".join(chunks).decode("utf-8")) if chunks else {}
    except (ValueError, UnicodeDecodeError):
        body = {}
    return status, body if isinstance(body, dict) else {}


def error_code(body: dict[str, Any]) -> str | None:
    """The OAuth ``error`` code of a reply, in either of the shapes OpenAI uses."""
    error = body.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return str(error["code"])
    return None
