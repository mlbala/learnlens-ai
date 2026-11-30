"""Provider runs and persisted hierarchical summaries (phase 06)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.db.base import GUID, Base, TimestampMixin, utcnow


class ProviderRun(Base):
    """One row per backend LLM or paid-API call: counts, ids, price — never content."""

    __tablename__ = "provider_runs"
    __table_args__ = (
        Index("ix_provider_runs_workspace_id_created_at", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    token_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_estimate_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="succeeded")
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    token_cached: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_thinking: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_estimated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Per-request priced calls (for example one web search) — not tokens.
    unit_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # priced | fallback | free | unpriced
    price_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # api | web
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="api", server_default="api"
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Summary(Base, TimestampMixin):
    __tablename__ = "summaries"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "scope_kind",
            "scope_id",
            "summary_kind",
            "revision",
            name="uq_summaries_scope_kind_revision",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        GUID(),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    scope_kind: Mapped[str] = mapped_column(String(32), nullable=False)  # video|chapter|chunk
    scope_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False, index=True)
    summary_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    coverage_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    provider_run_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(),
        ForeignKey("provider_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    cache_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ready")
