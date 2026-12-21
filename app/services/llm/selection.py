"""Model choices stored in ``app_settings``: defaults, per-agent overrides, notices.

Keys (all JSON, read tolerantly, written validated):

* ``llm_defaults``: per provider, ``{"slug": ..., "auto": bool}``. ``auto`` is
  true when the app picked the model, false after the user chose it.
* ``llm_overrides``: per agent role, ``{"provider": ..., "slug": ...}``.
* ``llm_notice``: per provider, at most one pending "new model available"
  notice, so a notice for one provider never overwrites another's. (A single
  notice stored by an earlier version is still read, as its provider's.)
* ``llm_refresh_status``: per provider, the outcome of the last list refresh.
* ``llm_limit_fallback``: true when the user chose to use the next provider
  (the OpenAI API key) while the plan's usage limit is in force. Off by
  default: the key is never used for a plan limit without this choice.

Model names are never written here by code, only slugs that a live list
returned. A bad row falls back to "nothing stored" instead of failing.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.db.repositories import settings as settings_repo
from app.services.llm.base import PROVIDER_NAMES, ROLES
from app.services.llm.listing import valid_slug

logger = logging.getLogger(__name__)

DEFAULTS_KEY: Final = "llm_defaults"
OVERRIDES_KEY: Final = "llm_overrides"
NOTICE_KEY: Final = "llm_notice"
STATUS_KEY: Final = "llm_refresh_status"
LIMIT_FALLBACK_KEY: Final = "llm_limit_fallback"


def _check_slug(value: str) -> str:
    if not valid_slug(value):
        raise ValueError("invalid model slug")
    return value


def _check_provider(value: str) -> str:
    if value not in PROVIDER_NAMES:
        raise ValueError("unknown provider")
    return value


class DefaultChoice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    slug: str
    auto: bool = True

    _slug = field_validator("slug")(_check_slug)


class OverrideChoice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    provider: str
    slug: str

    _slug = field_validator("slug")(_check_slug)
    _provider = field_validator("provider")(_check_provider)


class ModelNotice(BaseModel):
    """A pending "new model available" notice with its one-click target."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    provider: str
    slug: str
    display_name: str = ""
    current_slug: str | None = None
    created_at: datetime
    # True for a newly listed model whose capabilities nobody knows yet: the
    # notice then asks the user to run Test model and Test image support.
    capabilities_unknown: bool = False

    _slug = field_validator("slug")(_check_slug)
    _provider = field_validator("provider")(_check_provider)


class RefreshStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    at: datetime
    ok: bool
    count: int = 0
    message: str | None = None
    warning: str | None = None
    new_slugs: list[str] = Field(default_factory=list)


def _load_map[M: BaseModel](
    db: Session, key: str, model: type[M], allowed: tuple[str, ...]
) -> dict[str, M]:
    raw = settings_repo.get_value(db, key)
    if not isinstance(raw, dict):
        return {}
    result: dict[str, M] = {}
    for name, value in raw.items():
        if name not in allowed:
            continue
        try:
            result[name] = model.model_validate(value)
        except ValidationError:
            logger.warning("Ignoring an invalid %s entry for %s", key, name)
    return result


def _store_map(db: Session, key: str, values: dict[str, Any]) -> None:
    settings_repo.set_value(
        db, key, {name: value.model_dump(mode="json") for name, value in values.items()}
    )


# Defaults.


def defaults(db: Session) -> dict[str, DefaultChoice]:
    return _load_map(db, DEFAULTS_KEY, DefaultChoice, PROVIDER_NAMES)


def default_for(db: Session, provider: str) -> DefaultChoice | None:
    return defaults(db).get(provider)


def set_default(db: Session, provider: str, slug: str, *, auto: bool) -> DefaultChoice:
    _check_provider(provider)
    current = defaults(db)
    choice = DefaultChoice(slug=slug, auto=auto)
    current[provider] = choice
    _store_map(db, DEFAULTS_KEY, current)
    return choice


def clear_default(db: Session, provider: str) -> None:
    current = defaults(db)
    if current.pop(provider, None) is not None:
        _store_map(db, DEFAULTS_KEY, current)


# Per-agent overrides.


def overrides(db: Session) -> dict[str, OverrideChoice]:
    return _load_map(db, OVERRIDES_KEY, OverrideChoice, ROLES)


def set_override(db: Session, role: str, provider: str, slug: str | None) -> None:
    """Set or (with ``slug=None``) clear the override for one agent role."""
    if role not in ROLES:
        raise ValueError("unknown agent role")
    current = overrides(db)
    if slug is None:
        current.pop(role, None)
    else:
        current[role] = OverrideChoice(provider=provider, slug=slug)
    _store_map(db, OVERRIDES_KEY, current)


# Notices.


def notices(db: Session) -> dict[str, ModelNotice]:
    """Pending notices by provider."""
    raw = settings_repo.get_value(db, NOTICE_KEY)
    if not isinstance(raw, dict):
        return {}
    if "provider" in raw and "slug" in raw:
        # The single-notice shape of an earlier version.
        try:
            single = ModelNotice.model_validate(raw)
        except ValidationError:
            return {}
        return {single.provider: single}
    found = _load_map(db, NOTICE_KEY, ModelNotice, PROVIDER_NAMES)
    # A notice filed under the wrong provider key is ignored.
    return {name: value for name, value in found.items() if value.provider == name}


def notice(db: Session, provider: str | None = None) -> ModelNotice | None:
    """The pending notice for ``provider``; with None, the first one in provider order."""
    pending = notices(db)
    if provider is not None:
        return pending.get(provider)
    return next((pending[name] for name in PROVIDER_NAMES if name in pending), None)


def set_notice(db: Session, value: ModelNotice) -> None:
    """Store ``value`` as its provider's notice; other providers' notices stay."""
    current = notices(db)
    current[value.provider] = value
    _store_map(db, NOTICE_KEY, current)


def clear_notice(db: Session, provider: str | None = None) -> None:
    """Drop one provider's notice, or every notice with None."""
    if provider is None:
        settings_repo.delete_value(db, NOTICE_KEY)
        return
    current = notices(db)
    if current.pop(provider, None) is None:
        return
    if current:
        _store_map(db, NOTICE_KEY, current)
    else:
        settings_repo.delete_value(db, NOTICE_KEY)


# Refresh status.


def refresh_status(db: Session) -> dict[str, RefreshStatus]:
    return _load_map(db, STATUS_KEY, RefreshStatus, PROVIDER_NAMES)


def set_refresh_status(db: Session, provider: str, status: RefreshStatus) -> None:
    current = refresh_status(db)
    current[provider] = status
    _store_map(db, STATUS_KEY, current)


# Using the API key while the plan's usage limit is in force (opt-in).


def limit_fallback(db: Session) -> bool:
    return settings_repo.get_value(db, LIMIT_FALLBACK_KEY) is True


def set_limit_fallback(db: Session, enabled: bool) -> None:
    settings_repo.set_value(db, LIMIT_FALLBACK_KEY, bool(enabled))
