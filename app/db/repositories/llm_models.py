"""Queries on ``llm_models`` and ``model_uses``."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import LlmModel, ModelUse


def list_for(db: Session, provider: str, *, listed_only: bool = False) -> list[LlmModel]:
    """Rows of one provider, listed ones first in server order."""
    stmt = select(LlmModel).where(LlmModel.provider == provider)
    if listed_only:
        stmt = stmt.where(LlmModel.listed.is_(True))
    stmt = stmt.order_by(LlmModel.listed.desc(), LlmModel.server_order, LlmModel.slug)
    return list(db.scalars(stmt))


def get(db: Session, provider: str, slug: str) -> LlmModel | None:
    return db.scalar(select(LlmModel).where(LlmModel.provider == provider, LlmModel.slug == slug))


def add(db: Session, row: LlmModel) -> LlmModel:
    db.add(row)
    db.flush()
    return row


def add_use(db: Session, row: ModelUse) -> ModelUse:
    db.add(row)
    db.flush()
    return row


def uses_for(db: Session, output_kind: str, output_id: str) -> Sequence[ModelUse]:
    stmt = (
        select(ModelUse)
        .where(ModelUse.output_kind == output_kind, ModelUse.output_id == output_id)
        .order_by(ModelUse.created_at, ModelUse.id)
    )
    return list(db.scalars(stmt))
