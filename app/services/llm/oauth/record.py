"""The sealed sign-in record and its strict parser.

One JSON object lives in the secrets table under ``oauth:chatgpt_plan``::

    {
      "client_id": "<issued client id>",
      "subject": "<verified ID token sub>",
      "email": "<verified email, optional>",
      "host_id": "urn:uuid:<this install's ext_agent_host_id>",
      "issuer": "https://auth.openai.com",  # the origin that issued the tokens
      "ended": "refused" | "unverified",   # optional: why the tokens were cleared
      "tokens": {                         # absent after sign-out or a terminal refresh error
        "access": "...", "refresh": "...", "id": "...",
        "scopes": ["openid", ...],
        "expires_at": <unix seconds>,
        "earliest_refresh_at": <unix seconds, optional>
      }
    }

``issuer`` pins the record to the issuer origin it came from. A record whose
issuer differs from :func:`constants.issuer` (for example a real sign-in seen
while the test-only issuer override is on) is never refreshed, revoked or
used, so a real token can never be sent to a local test server. Records saved
before the field existed were all made against OpenAI and read as such.

The dataclasses hide every token and the account identity from ``repr`` so an
accidental log line or traceback never carries them.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any

from app.services.llm.oauth.constants import DIRECT_SCOPE, DYNAMIC_CLIENT_ID, PRODUCTION_ISSUER

HOST_ID_PATTERN = re.compile(
    r"urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_CLIENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_.~:-]{1,256}")
MAX_TOKEN_CHARS = 16_384
MAX_ISSUER_CHARS = 256
ENDED_CODES = frozenset({"refused", "unverified"})


def is_text(value: Any, limit: int = MAX_TOKEN_CHARS) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def is_issued_client_id(value: Any) -> bool:
    """An id OpenAI issued: well formed and never the registration placeholder."""
    return (
        isinstance(value, str)
        and value != DYNAMIC_CLIENT_ID
        and _CLIENT_ID_PATTERN.fullmatch(value) is not None
    )


@dataclass(frozen=True, slots=True)
class Tokens:
    access: str = field(repr=False)
    refresh: str = field(repr=False)
    id_token: str = field(repr=False)
    scopes: tuple[str, ...]
    expires_at: float
    earliest_refresh_at: float | None = None

    @property
    def plan_allowed(self) -> bool:
        return DIRECT_SCOPE in self.scopes

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "access": self.access,
            "refresh": self.refresh,
            "id": self.id_token,
            "scopes": list(self.scopes),
            "expires_at": self.expires_at,
        }
        if self.earliest_refresh_at is not None:
            data["earliest_refresh_at"] = self.earliest_refresh_at
        return data


@dataclass(frozen=True, slots=True)
class Record:
    client_id: str
    subject: str = field(repr=False)
    host_id: str
    email: str | None = field(default=None, repr=False)
    tokens: Tokens | None = None
    issuer: str = PRODUCTION_ISSUER
    ended: str | None = None

    def without_tokens(self, ended: str | None = None) -> Record:
        """The record with its tokens cleared; ``ended`` says why when it was not the user."""
        return replace(self, tokens=None, ended=ended)

    def with_tokens(self, tokens: Tokens) -> Record:
        return replace(self, tokens=tokens, ended=None)

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "client_id": self.client_id,
            "subject": self.subject,
            "host_id": self.host_id,
            "issuer": self.issuer,
        }
        if self.email is not None:
            data["email"] = self.email
        if self.tokens is not None:
            data["tokens"] = self.tokens.to_json()
        if self.ended is not None:
            data["ended"] = self.ended
        return data

    def dumps(self) -> str:
        """Canonical JSON, so two equal records always seal the same plaintext."""
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))


def _parse_tokens(raw: Any) -> Tokens | None:
    if not isinstance(raw, dict):
        return None
    scopes = raw.get("scopes")
    refresh = raw.get("refresh")
    earliest = raw.get("earliest_refresh_at")
    if (
        not is_text(raw.get("access"))
        or not isinstance(refresh, str)
        or len(refresh) > MAX_TOKEN_CHARS
        or not is_text(raw.get("id"))
        or not isinstance(scopes, list)
        or not scopes
        or not all(is_text(scope, 256) for scope in scopes)
        or not is_number(raw.get("expires_at"))
        or (DIRECT_SCOPE in scopes and not refresh)
        or (earliest is not None and not is_number(earliest))
    ):
        return None
    return Tokens(
        access=raw["access"],
        refresh=refresh,
        id_token=raw["id"],
        scopes=tuple(scopes),
        expires_at=float(raw["expires_at"]),
        earliest_refresh_at=None if earliest is None else float(earliest),
    )


def parse_record(text: str) -> Record | None:
    """The record in ``text``, or None when it is not a valid record."""
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    email = raw.get("email")
    issuer = raw.get("issuer", PRODUCTION_ISSUER)
    ended = raw.get("ended")
    if (
        not is_issued_client_id(raw.get("client_id"))
        or not is_text(raw.get("subject"), 512)
        or not isinstance(raw.get("host_id"), str)
        or not HOST_ID_PATTERN.fullmatch(raw["host_id"])
        or (email is not None and not is_text(email, 320))
        or not is_text(issuer, MAX_ISSUER_CHARS)
        or (ended is not None and ended not in ENDED_CODES)
    ):
        return None
    tokens = None
    if raw.get("tokens") is not None:
        tokens = _parse_tokens(raw["tokens"])
        if tokens is None:
            return None
    return Record(
        client_id=raw["client_id"],
        subject=raw["subject"],
        host_id=raw["host_id"],
        email=email,
        tokens=tokens,
        issuer=issuer,
        ended=ended if tokens is None else None,
    )
