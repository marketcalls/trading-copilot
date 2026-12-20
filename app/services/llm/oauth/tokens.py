"""ID token verification and token endpoint reply validation.

Pure functions apart from :func:`fetch_jwks`; the exchange, the refresh and
their tests share them.
"""

from __future__ import annotations

import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt

from app.services.llm.oauth import constants, errors
from app.services.llm.oauth.http import request
from app.services.llm.oauth.record import Tokens, is_number, is_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Identity:
    """Who a verified ID token names. No repr of the subject or email."""

    subject: str = field(repr=False)
    email: str | None = field(default=None, repr=False)
    issued_at: float = 0.0
    expires_at: float = 0.0


async def fetch_jwks(client: httpx.AsyncClient) -> jwt.PyJWKSet:
    """The issuer's signing keys.

    Raises:
        OAuthError: When they cannot be fetched or parsed.
    """
    status, body = await request(client, "GET", constants.jwks_endpoint())
    if status != 200:
        raise errors.OAuthError(errors.KEYS_UNAVAILABLE)
    try:
        return jwt.PyJWKSet.from_dict(body)
    except (jwt.PyJWKError, jwt.PyJWKSetError, KeyError, TypeError, ValueError):
        raise errors.OAuthError(errors.KEYS_UNAVAILABLE) from None


def verify_id_token(
    keys: jwt.PyJWKSet,
    token: str,
    client_id: str,
    *,
    nonce: str | None,
    now: float | None = None,
) -> Identity:
    """Check signature, algorithm, issuer, audience, expiry, issue time and nonce.

    Only RS256 and ES256 are accepted and the key's own algorithm must match
    the header, so neither ``none`` nor an HMAC confusion can pass. A 30 s
    leeway absorbs clock skew between this computer and the issuer.

    Raises:
        OAuthError: On any mismatch; the reason is logged, never the token.
    """
    current = time.time() if now is None else now
    try:
        header = jwt.get_unverified_header(token)
        algorithm, kid = header.get("alg"), header.get("kid")
        if algorithm not in constants.ID_TOKEN_ALGORITHMS or not isinstance(kid, str):
            raise ValueError("unexpected header")
        key = keys[kid]
        if key.algorithm_name != algorithm:
            raise ValueError("key and algorithm disagree")
        claims = jwt.decode(
            token,
            key=key.key,
            algorithms=[algorithm],
            audience=client_id,
            issuer=constants.issuer(),
            leeway=constants.ID_TOKEN_LEEWAY_SECONDS,
            options={"require": ["iss", "aud", "sub", "exp", "iat"]},
        )
        subject = claims.get("sub")
        issued_at, expires_at = claims.get("iat"), claims.get("exp")
        if not is_text(subject, 512):
            raise ValueError("no subject")
        if not is_number(issued_at) or not is_number(expires_at):
            raise ValueError("no lifetime")
        if issued_at > current + constants.ID_TOKEN_LEEWAY_SECONDS:
            raise ValueError("issued in the future")
        audience = claims.get("aud")
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client_id:
            raise ValueError("ambiguous audience")
        if nonce is not None:
            seen = claims.get("nonce")
            if not isinstance(seen, str) or not hmac.compare_digest(
                seen.encode("utf-8"), nonce.encode("utf-8")
            ):
                raise ValueError("nonce mismatch")
        email = claims.get("email")
    except (jwt.PyJWTError, jwt.PyJWKError, KeyError, ValueError, TypeError) as exc:
        logger.warning("A ChatGPT ID token was refused: %s", _reason(exc))
        raise errors.OAuthError(errors.UNVERIFIED) from None
    return Identity(
        subject=subject,
        email=email if is_text(email, 320) else None,
        issued_at=float(issued_at),
        expires_at=float(expires_at),
    )


def _reason(exc: Exception) -> str:
    """A log-safe reason: our own fixed messages, else the class name only."""
    if type(exc) is ValueError and exc.args and isinstance(exc.args[0], str):
        return exc.args[0]
    return type(exc).__name__


def split_scopes(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, str):
        return None
    scopes = tuple(value.split())
    return scopes or None


def parse_token_set(
    body: dict[str, Any],
    *,
    previous: Tokens | None = None,
    require_id: bool = False,
    fallback_scopes: tuple[str, ...] | None = None,
    now: float | None = None,
) -> Tokens:
    """The tokens in a token endpoint reply, validated.

    Rules: ``token_type`` Bearer; ``expires_in`` a number in (0, 86400];
    an ``id_token`` when ``require_id``; scopes from the reply, else the
    callback, else the previous set; and a refresh token whenever the direct
    scope is granted, because without one the plan access dies within the hour.

    Raises:
        OAuthError: When the reply breaks a rule.
    """
    access = body.get("access_token")
    token_type = body.get("token_type")
    expires_in = body.get("expires_in")
    scope = body.get("scope")
    id_token = body.get("id_token")
    if (
        not is_text(access)
        or not isinstance(token_type, str)
        or token_type.lower() != "bearer"
        or not is_number(expires_in)
        or not 0 < expires_in <= constants.MAX_TOKEN_LIFETIME_SECONDS
        or (scope is not None and not isinstance(scope, str))
        or (id_token is not None and not is_text(id_token))
        or (require_id and id_token is None)
    ):
        raise errors.OAuthError(errors.INCOMPLETE)
    identity = id_token if id_token is not None else (previous.id_token if previous else None)
    scopes = split_scopes(scope) or fallback_scopes or (previous.scopes if previous else None)
    if not identity or not scopes:
        raise errors.OAuthError(errors.INCOMPLETE)
    refresh = body.get("refresh_token")
    refresh = refresh if is_text(refresh) else ""
    if constants.DIRECT_SCOPE in scopes and not refresh:
        raise errors.OAuthError(errors.INCOMPLETE)
    earliest = body.get("earliest_refresh_at")
    current = time.time() if now is None else now
    return Tokens(
        access=access,
        refresh=refresh,
        id_token=identity,
        scopes=tuple(scopes),
        expires_at=current + float(expires_in),
        earliest_refresh_at=float(earliest) if is_number(earliest) else None,
    )
