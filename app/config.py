"""Application configuration loaded from environment variables and .env.

Only app-level values live here. User preferences (OpenAlgo host, timeframe
stack, theme) live in the ``app_settings`` table, and user secrets live sealed
in the ``secrets`` table.

The settings object fails fast: a missing, malformed or too-short key stops the
app at startup instead of silently running with weak crypto.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

ENCRYPTION_KEY_BYTES = 32
MIN_PEPPER_BYTES = 16
MIN_SALT_BYTES = 16


def decode_b64(value: str) -> bytes:
    """Decode standard or URL-safe base64, with or without padding."""
    cleaned = value.strip().replace("-", "+").replace("_", "/")
    cleaned += "=" * (-len(cleaned) % 4)
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("must be base64 encoded") from exc


class Settings(BaseSettings):
    """Typed view of the COPILOT_* environment."""

    model_config = SettingsConfigDict(
        env_prefix="COPILOT_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        # Never echo a rejected key back in the startup error message.
        hide_input_in_errors=True,
    )

    encryption_key: SecretStr
    pepper: SecretStr
    salt: SecretStr

    host: str = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = 8100
    data_dir: Path = Path("data")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Session lifetime: idle timeout is refreshed on every request, the
    # absolute limit is not, so a stolen cookie cannot be kept alive forever.
    session_idle_minutes: Annotated[int, Field(ge=1, le=24 * 60)] = 120
    session_max_hours: Annotated[int, Field(ge=1, le=24 * 30)] = 24
    # Only set this when serving behind HTTPS; on plain loopback HTTP a Secure
    # cookie would never be sent back and login would loop.
    cookie_secure: bool = False
    # Apply Alembic migrations on startup so "uv run copilot" just works.
    auto_migrate: bool = True
    # The app has no TLS and is meant for loopback only. Binding to any other
    # address must be an explicit, separate decision, and then needs Secure
    # cookies (which in turn need an HTTPS proxy in front).
    allow_non_loopback: bool = False
    # Extra Host header names to accept, comma separated (for example the LAN
    # name used with allow_non_loopback). Loopback names are always accepted.
    extra_hosts: str = ""
    # Oldest date an indicator warm-up look-back reaches. The broker's D
    # history starts in 2001; older years would only cost no_data calls.
    history_floor: date = date(2000, 1, 1)

    @field_validator("encryption_key")
    @classmethod
    def _check_encryption_key(cls, value: SecretStr) -> SecretStr:
        raw = decode_b64(value.get_secret_value())
        if len(raw) != ENCRYPTION_KEY_BYTES:
            raise ValueError(
                f"must decode to exactly {ENCRYPTION_KEY_BYTES} bytes; "
                "run scripts/init_env.py to generate one"
            )
        return value

    @field_validator("pepper")
    @classmethod
    def _check_pepper(cls, value: SecretStr) -> SecretStr:
        if len(decode_b64(value.get_secret_value())) < MIN_PEPPER_BYTES:
            raise ValueError(f"must decode to at least {MIN_PEPPER_BYTES} bytes")
        return value

    @field_validator("salt")
    @classmethod
    def _check_salt(cls, value: SecretStr) -> SecretStr:
        if len(decode_b64(value.get_secret_value())) < MIN_SALT_BYTES:
            raise ValueError(f"must decode to at least {MIN_SALT_BYTES} bytes")
        return value

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        value = value.strip().lower()
        if value == "localhost":
            return value
        try:
            ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("must be an IP address or 'localhost'") from exc
        return value

    @model_validator(mode="after")
    def _check_exposure(self) -> Settings:
        if self.is_loopback:
            return self
        if not self.allow_non_loopback:
            raise ValueError(
                f"host {self.host} is not a loopback address. The app has no TLS and "
                "is meant for 127.0.0.1 only; set COPILOT_ALLOW_NON_LOOPBACK=true "
                "(and COPILOT_COOKIE_SECURE=true behind HTTPS) to override"
            )
        if not self.cookie_secure:
            raise ValueError(
                "COPILOT_ALLOW_NON_LOOPBACK=true requires COPILOT_COOKIE_SECURE=true, "
                "so session cookies never travel over plain HTTP on a network"
            )
        return self

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @property
    def is_loopback(self) -> bool:
        return self.host == "localhost" or ipaddress.ip_address(self.host).is_loopback

    @property
    def allowed_hosts(self) -> list[str]:
        """Host header values the app answers to (without port).

        Checking the Host header is what stops DNS rebinding: a foreign site
        that rebinds its own name to 127.0.0.1 still sends its own name.
        """
        hosts = {"127.0.0.1", "localhost", "[::1]"}
        extra = [h.strip().lower() for h in self.extra_hosts.split(",") if h.strip()]
        for host in [self.host, *extra]:
            hosts.add(f"[{host}]" if ":" in host and not host.startswith("[") else host)
        return sorted(hosts)

    # Derived values. Raw key bytes are exposed as properties so callers never
    # need to touch the SecretStr wrappers or re-implement decoding.

    @property
    def encryption_key_bytes(self) -> bytes:
        return decode_b64(self.encryption_key.get_secret_value())

    @property
    def pepper_bytes(self) -> bytes:
        return decode_b64(self.pepper.get_secret_value())

    @property
    def salt_bytes(self) -> bytes:
        return decode_b64(self.salt.get_secret_value())

    @property
    def resolved_data_dir(self) -> Path:
        """Absolute data dir; relative paths resolve against the project root."""
        path = self.data_dir.expanduser()
        return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()

    @property
    def db_path(self) -> Path:
        return self.resolved_data_dir / "copilot.db"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def logs_dir(self) -> Path:
        return self.resolved_data_dir / "logs"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings. Tests build ``Settings`` directly instead."""
    return Settings()  # type: ignore[call-arg]
