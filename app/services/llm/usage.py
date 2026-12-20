"""Which model produced which output, for traceability from Phase 5 onwards.

Every agent output (an analysis, a reflection, a skill draft, ...) calls
:func:`record_model_use` once with the provider and slug it actually ran on
and the token counts from Agno's run metrics. Cost is deliberately absent: a
plan turn has no per-token price, and an API price would mislead.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy.orm import Session

from app.db.models import ModelUse
from app.db.repositories import llm_models as models_repo
from app.services.llm.base import PROVIDER_NAMES
from app.services.llm.listing import valid_slug

TOKEN_FIELDS: Final = ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens")
MAX_KIND: Final = 32
MAX_OUTPUT_ID: Final = 64


def _token(tokens: Any, name: str) -> int | None:
    if tokens is None:
        return None
    value = tokens.get(name) if isinstance(tokens, Mapping) else getattr(tokens, name, None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def record_model_use(
    db: Session,
    output_kind: str,
    output_id: str | int,
    provider: str,
    slug: str,
    tokens: Mapping[str, Any] | Any | None = None,
    *,
    commit: bool = True,
) -> ModelUse:
    """Store one model use.

    Args:
        db: The session to write with.
        output_kind: What was produced, for example ``analysis`` or ``skill``.
        output_id: The produced row's id.
        provider: ``chatgpt_plan`` or ``openai_key``.
        slug: The model slug that ran.
        tokens: A mapping or an object with ``input_tokens``, ``output_tokens``,
            ``total_tokens`` and ``reasoning_tokens`` (Agno's ``RunOutput.metrics``
            fits); missing or invalid counts are stored as NULL.
        commit: Set False to commit together with the output row.
    """
    kind = output_kind.strip()
    if not kind or len(kind) > MAX_KIND:
        raise ValueError("output_kind must be 1 to 32 characters")
    ident = str(output_id).strip()
    if not ident or len(ident) > MAX_OUTPUT_ID:
        raise ValueError("output_id must be 1 to 64 characters")
    if provider not in PROVIDER_NAMES:
        raise ValueError("unknown provider")
    if not valid_slug(slug):
        raise ValueError("invalid model slug")
    row = ModelUse(
        output_kind=kind,
        output_id=ident,
        provider=provider,
        slug=slug,
        **{name: _token(tokens, name) for name in TOKEN_FIELDS},
    )
    models_repo.add_use(db, row)
    if commit:
        db.commit()
    return row


def uses_for(db: Session, output_kind: str, output_id: str | int) -> Sequence[ModelUse]:
    """Every recorded model use of one output, oldest first."""
    return models_repo.uses_for(db, output_kind, str(output_id))
