"""Typed user preferences stored in ``app_settings``.

Each key has a pydantic type and a default. Reads fall back to the default
when a row is missing or holds a value that no longer validates (for example
after a schema change), so a bad row can never take the app down. Writes are
validated, so bad values never reach the table.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.core.markets import DEFAULT_TF_STACK, EXCHANGES
from app.db.repositories import settings as settings_repo

logger = logging.getLogger(__name__)

ANSWER_STYLES = ("structured_brief", "concise", "detailed")
THEMES = ("system", "light", "dark")

AnswerStyle = Literal["structured_brief", "concise", "detailed"]
Theme = Literal["system", "light", "dark"]

_TF_CODE = re.compile(r"^[A-Za-z0-9]{1,16}$")
_SYMBOL = re.compile(r"^[A-Za-z0-9&._-]{1,64}$")


class TestSymbol(BaseModel):
    """Symbol used by the connection test and the history probe."""

    __test__ = False  # not a pytest test class despite the name
    model_config = ConfigDict(frozen=True)

    symbol: str = "RELIANCE"
    exchange: str = "NSE"

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        value = value.strip().upper()
        if not _SYMBOL.match(value):
            raise ValueError("symbol may contain only letters, digits, & . _ -")
        return value

    @field_validator("exchange")
    @classmethod
    def _exchange(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in EXCHANGES:
            raise ValueError(f"exchange must be one of {', '.join(EXCHANGES)}")
        return value


class ConnectionCheck(BaseModel):
    """Outcome of the last OpenAlgo connection test. Never holds secrets."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    checked_at: datetime
    error_type: str | None = None
    message: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


def _validate_host(value: str) -> str:
    """Validate and normalise an OpenAlgo base URL.

    The result is canonical (lower-case scheme and host name, no trailing
    slash) because the stored API key is bound to this exact string.
    """
    value = value.strip().rstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError("must be an http or https URL such as http://127.0.0.1:5000") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be an http or https URL such as http://127.0.0.1:5000")
    if parts.username or parts.password:
        raise ValueError("must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("must not contain a query or fragment")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    return f"{scheme}://{netloc}{parts.path}"


def _validate_stack(value: list[str]) -> list[str]:
    cleaned: list[str] = []
    for code in value:
        code = code.strip()
        if not _TF_CODE.match(code):
            raise ValueError(f"invalid timeframe code: {code!r}")
        # The UI label for hourly is "1H" but codes follow the SDK ("1h").
        if code.endswith("H") and code[:-1].isdigit():
            code = code[:-1] + "h"
        if code in cleaned:
            raise ValueError(f"duplicate timeframe: {code}")
        cleaned.append(code)
    if not 1 <= len(cleaned) <= 8:
        raise ValueError("stack must have between 1 and 8 timeframes")
    return cleaned


class Preferences(BaseModel):
    """All preferences with their defaults. Field names equal setting keys."""

    model_config = ConfigDict(frozen=True)

    openalgo_host: str = "http://127.0.0.1:5000"
    default_tf_stack: list[str] = Field(default_factory=lambda: list(DEFAULT_TF_STACK))
    answer_style: AnswerStyle = "structured_brief"
    theme: Theme = "system"
    test_symbol: TestSymbol = Field(default_factory=TestSymbol)
    last_connection_check: ConnectionCheck | None = None

    @field_validator("openalgo_host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _validate_host(value)

    @field_validator("default_tf_stack")
    @classmethod
    def _check_stack(cls, value: list[str]) -> list[str]:
        return _validate_stack(value)


SETTING_KEYS: tuple[str, ...] = tuple(Preferences.model_fields)
_DEFAULTS = Preferences()

ChangeListener = Callable[[str, Any], None]


class UnknownSettingError(KeyError):
    pass


class SettingsService:
    """Read and write typed preferences.

    Listeners registered with ``subscribe`` are called after a successful
    commit with (key, new_value); the OpenAlgo gateway uses this to rebuild
    its client when ``openalgo_host`` changes.
    """

    def __init__(self) -> None:
        self._listeners: list[ChangeListener] = []
        self._adapters: dict[str, TypeAdapter[Any]] = {}

    def subscribe(self, listener: ChangeListener) -> None:
        self._listeners.append(listener)

    def _adapter(self, key: str) -> TypeAdapter[Any]:
        if key not in SETTING_KEYS:
            raise UnknownSettingError(key)
        adapter = self._adapters.get(key)
        if adapter is None:
            # Used to dump typed values to JSON; validation goes through
            # Preferences so the model's field validators always apply.
            adapter = TypeAdapter(Preferences.model_fields[key].annotation)
            self._adapters[key] = adapter
        return adapter

    def _coerce(self, key: str, value: Any) -> Any:
        model = Preferences.model_validate({key: value})
        return getattr(model, key)

    def get(self, db: Session, key: str) -> Any:
        """Typed value for ``key`` (the default if unset or invalid)."""
        self._adapter(key)
        raw = settings_repo.get_value(db, key)
        if raw is None:
            return getattr(_DEFAULTS, key)
        try:
            return self._coerce(key, raw)
        except ValidationError:
            logger.warning("Stored setting %s is invalid; using the default", key)
            return getattr(_DEFAULTS, key)

    def get_all(self, db: Session) -> Preferences:
        stored = settings_repo.all_values(db)
        values = {key: self.get(db, key) for key in SETTING_KEYS if key in stored}
        return _DEFAULTS.model_copy(update=values)

    def set(self, db: Session, key: str, value: Any, *, commit: bool = True) -> Any:
        """Validate and store one value. Raises pydantic ValidationError if invalid."""
        typed = self._coerce(key, value)
        adapter = self._adapter(key)
        settings_repo.set_value(db, key, adapter.dump_python(typed, mode="json"))
        if commit:
            db.commit()
            self._notify(key, typed)
        return typed

    def update(self, db: Session, changes: dict[str, Any]) -> Preferences:
        """Validate all changes first, then store them in one transaction."""
        for key in changes:
            self._adapter(key)
        validated = Preferences.model_validate(
            {**self.get_all(db).model_dump(mode="json"), **changes}
        )
        for key in changes:
            typed = getattr(validated, key)
            settings_repo.set_value(db, key, self._adapter(key).dump_python(typed, mode="json"))
        db.commit()
        for key in changes:
            self._notify(key, getattr(validated, key))
        return validated

    def reset(self, db: Session, key: str) -> Any:
        self._adapter(key)
        settings_repo.delete_value(db, key)
        db.commit()
        default = getattr(_DEFAULTS, key)
        self._notify(key, default)
        return default

    # Convenience accessors used across features.

    def openalgo_host(self, db: Session) -> str:
        return cast(str, self.get(db, "openalgo_host"))

    def default_tf_stack(self, db: Session) -> list[str]:
        return cast(list[str], self.get(db, "default_tf_stack"))

    def theme(self, db: Session) -> str:
        return cast(str, self.get(db, "theme"))

    def test_symbol(self, db: Session) -> TestSymbol:
        return cast(TestSymbol, self.get(db, "test_symbol"))

    def record_connection_check(
        self,
        db: Session,
        *,
        ok: bool,
        checked_at: datetime,
        error_type: str | None = None,
        message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> ConnectionCheck:
        check = ConnectionCheck(
            ok=ok,
            checked_at=checked_at,
            error_type=error_type,
            message=message,
            details=details or {},
        )
        return cast(ConnectionCheck, self.set(db, "last_connection_check", check))

    def _notify(self, key: str, value: Any) -> None:
        for listener in self._listeners:
            try:
                listener(key, value)
            except Exception:
                # A failing listener must not undo a committed change.
                logger.exception("Settings listener failed for key %s", key)
