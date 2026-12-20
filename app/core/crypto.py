"""Key derivation and authenticated encryption for stored user secrets.

Design:
- One master key (COPILOT_ENCRYPTION_KEY) never encrypts anything directly.
  HKDF-SHA256 with the app salt derives independent sub-keys per purpose, so
  a weakness in one use (for example cookie signing) cannot leak the key used
  for secrets.
- Secrets are sealed with AES-256-GCM. The token format is
  ``v1:<kid>:<b64url(nonce12 + ciphertext_and_tag)>``. The kid identifies the
  sub-key so a future key rotation can open old tokens while sealing new ones.
- The AAD binds each ciphertext to its secret name. A ciphertext copied from
  one row to another (say, from ``oauth:chatgpt`` to ``openalgo_api_key``)
  fails to open instead of being silently accepted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_VERSION = "v1"  # noqa: S105  (format tag, not a credential)
NONCE_BYTES = 12
SUBKEY_BYTES = 32
AAD_PREFIX = b"trading-copilot-secret\x00"

# HKDF info labels. They must stay distinct and must never change once data
# has been sealed, or existing secrets and sessions become unreadable.
INFO_SECRETS = b"trading-copilot/v1/secrets-aes-256-gcm"
INFO_SESSIONS = b"trading-copilot/v1/session-signing"


class CryptoError(Exception):
    """Raised when a token cannot be opened. The message never holds secrets."""


def derive_subkey(master_key: bytes, salt: bytes, info: bytes, length: int = SUBKEY_BYTES) -> bytes:
    """HKDF-SHA256(master_key, salt, info) -> ``length`` bytes."""
    if len(master_key) < 32:
        raise ValueError("master key must be at least 32 bytes")
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(master_key)


def key_id(subkey: bytes) -> str:
    """Short public identifier of a sub-key.

    It is a hash of the derived key under a fixed label, which reveals nothing
    usable about the key but changes whenever the master key or salt changes.
    """
    return "k" + hashlib.sha256(b"trading-copilot/kid\x00" + subkey).hexdigest()[:8]


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def build_aad(name: str) -> bytes:
    return AAD_PREFIX + name.encode("utf-8")


class SecretBox:
    """Seals and opens named secrets with AES-256-GCM."""

    def __init__(self, keys: Mapping[str, bytes], current_kid: str) -> None:
        if current_kid not in keys:
            raise ValueError("current kid must be one of the provided keys")
        for key in keys.values():
            if len(key) != SUBKEY_BYTES:
                raise ValueError("AES-256-GCM keys must be 32 bytes")
        self._keys = dict(keys)
        self._current_kid = current_kid

    @classmethod
    def from_master(cls, master_key: bytes, salt: bytes) -> SecretBox:
        subkey = derive_subkey(master_key, salt, INFO_SECRETS)
        kid = key_id(subkey)
        return cls({kid: subkey}, kid)

    @property
    def kid(self) -> str:
        return self._current_kid

    def seal(self, name: str, plaintext: str) -> str:
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = AESGCM(self._keys[self._current_kid]).encrypt(
            nonce, plaintext.encode("utf-8"), build_aad(name)
        )
        return f"{TOKEN_VERSION}:{self._current_kid}:{_b64url_encode(nonce + ciphertext)}"

    def open(self, name: str, token: str) -> str:
        parts = token.split(":")
        if len(parts) != 3 or parts[0] != TOKEN_VERSION:
            raise CryptoError("unsupported token format")
        _, kid, body = parts
        key = self._keys.get(kid)
        if key is None:
            raise CryptoError("unknown key id; was the encryption key changed?")
        try:
            blob = _b64url_decode(body)
        except (binascii.Error, ValueError) as exc:
            raise CryptoError("malformed token") from exc
        if len(blob) < NONCE_BYTES + 16:
            raise CryptoError("malformed token")
        nonce, ciphertext = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
        try:
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, build_aad(name))
        except InvalidTag as exc:
            raise CryptoError("token failed authentication") from exc
        return plaintext.decode("utf-8")


@dataclass(frozen=True, slots=True)
class DerivedKeys:
    """All purpose-specific keys derived from the app master key."""

    secret_box: SecretBox
    session_key: bytes

    @classmethod
    def from_master(cls, master_key: bytes, salt: bytes) -> DerivedKeys:
        return cls(
            secret_box=SecretBox.from_master(master_key, salt),
            session_key=derive_subkey(master_key, salt, INFO_SESSIONS),
        )


# Below this length the last four characters would reveal too much of the
# secret, so the fingerprint falls back to the hash alone.
_MIN_LEN_FOR_TAIL = 12


def fingerprint(secret: str) -> str:
    """Display-only fingerprint such as ``...a1b2 #3f9c0d12``.

    It lets the user tell which key is stored without ever showing it back.
    """
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:8]
    if len(secret) >= _MIN_LEN_FOR_TAIL:
        return f"...{secret[-4:]} #{digest}"
    return f"#{digest}"
