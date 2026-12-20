"""PKCE S256 (RFC 7636), plus the state and nonce values of one sign-in."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field

# RFC 7636 section 4.1: 43 to 128 characters from the unreserved set.
_VERIFIER = re.compile(r"[A-Za-z0-9\-._~]{43,128}")


def new_verifier() -> str:
    """A fresh code verifier: 64 random bytes, base64url, 86 characters."""
    return secrets.token_urlsafe(64)


def challenge(verifier: str) -> str:
    """The S256 code challenge for ``verifier``.

    Raises:
        ValueError: When the verifier is not RFC 7636 shaped.
    """
    if not _VERIFIER.fullmatch(verifier):
        raise ValueError("a PKCE verifier is 43 to 128 unreserved characters")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def new_state() -> str:
    """An unguessable value the callback must echo (CSRF protection for the redirect)."""
    return secrets.token_urlsafe(32)


def new_nonce() -> str:
    """An unguessable value the ID token must carry (replay protection)."""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True, slots=True)
class PkcePair:
    """The secrets of one authorization. No repr, so they never reach a log."""

    verifier: str = field(repr=False)
    state: str = field(repr=False)
    nonce: str = field(repr=False)

    @property
    def challenge(self) -> str:
        return challenge(self.verifier)

    @classmethod
    def generate(cls) -> PkcePair:
        return cls(verifier=new_verifier(), state=new_state(), nonce=new_nonce())
