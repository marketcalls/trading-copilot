"""Discovered language models and the record of which model produced what.

``llm_models`` caches each provider's live model list with tri-state
capabilities (NULL means unknown) and the image probe result. Rows are never
deleted when a model disappears from the list: ``listed`` goes false, so
``first_seen`` survives a model that comes back and history keeps its name.

``model_uses`` is the traceability log for Phase 5 onwards: every agent
output records the provider, slug and token counts that produced it.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0005.
LLM_PROVIDERS: tuple[str, ...] = ("chatgpt_plan", "openai_key")
CAPABILITY_SOURCES: tuple[str, ...] = ("curated", "probe", "unknown")
VISION_PROBE_RESULTS: tuple[str, ...] = ("passed", "failed", "unknown")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class LlmModel(Base):
    """One model of one provider's live list."""

    __tablename__ = "llm_models"
    __table_args__ = (
        UniqueConstraint("provider", "slug", name="uq_llm_models_provider_slug"),
        CheckConstraint(_in_list("provider", LLM_PROVIDERS), name="provider"),
        CheckConstraint(
            _in_list("capability_source", CAPABILITY_SOURCES), name="capability_source"
        ),
        CheckConstraint(_in_list("vision_probe", VISION_PROBE_RESULTS), name="vision_probe"),
        Index("ix_llm_models_provider_listed", "provider", "listed"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(16))
    slug: Mapped[str] = mapped_column(String(128))
    display_name: Mapped[str] = mapped_column(String(128))
    server_order: Mapped[int] = mapped_column(Integer, default=0)
    listed: Mapped[bool] = mapped_column(Boolean, default=True)

    supports_vision: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    supports_tools: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    supports_reasoning: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    context_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capability_source: Mapped[str] = mapped_column(String(8), default="unknown")

    vision_probe: Mapped[str] = mapped_column(String(8), default="unknown")
    probed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    probe_note: Mapped[str | None] = mapped_column(String(300), nullable=True)

    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_test_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_test_note: Mapped[str | None] = mapped_column(String(300), nullable=True)

    first_seen: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    @property
    def effective_vision(self) -> bool | None:
        """What image gating should believe: a probe result beats the table."""
        if self.vision_probe == "passed":
            return True
        if self.vision_probe == "failed":
            return False
        return self.supports_vision

    def __repr__(self) -> str:
        return f"LlmModel(provider={self.provider!r}, slug={self.slug!r})"


class ModelUse(Base):
    """Which provider and model produced one output (an analysis, a skill, ...)."""

    __tablename__ = "model_uses"
    __table_args__ = (
        CheckConstraint(_in_list("provider", LLM_PROVIDERS), name="provider"),
        Index("ix_model_uses_output", "output_kind", "output_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    output_kind: Mapped[str] = mapped_column(String(32))
    output_id: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(16))
    slug: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ModelUse(output_kind={self.output_kind!r}, slug={self.slug!r})"
