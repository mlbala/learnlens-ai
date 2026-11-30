"""One LLM call ledger: extend provider_runs with user, trace, token detail, and price columns.

Revision ID: 20261130_0014
Revises: 20261123_0013
Create Date: 2026-11-30

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0014"
down_revision: str | None = "20261123_0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUID = sa.Uuid(as_uuid=True)


def upgrade() -> None:
    with op.batch_alter_table("provider_runs") as batch:
        batch.add_column(sa.Column("user_id", _GUID, nullable=True))
        batch.add_column(sa.Column("request_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("trace_id", sa.String(64), nullable=True))
        batch.add_column(
            sa.Column("attempt", sa.Integer(), nullable=False, server_default=sa.text("1"))
        )
        batch.add_column(sa.Column("token_cached", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("token_thinking", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column("tokens_estimated", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("unit_count", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("price_version", sa.String(64), nullable=True))
        batch.add_column(sa.Column("price_status", sa.String(16), nullable=True))
        batch.add_column(sa.Column("source", sa.String(16), nullable=False, server_default="api"))
        batch.add_column(sa.Column("idempotency_key", sa.String(128), nullable=True))
        batch.create_foreign_key(
            "fk_provider_runs_user_id_users",
            "users",
            ["user_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_unique_constraint("uq_provider_runs_idempotency_key", ["idempotency_key"])
        batch.create_index("ix_provider_runs_request_id", ["request_id"])
        batch.create_index(
            "ix_provider_runs_workspace_id_created_at", ["workspace_id", "created_at"]
        )


def downgrade() -> None:
    with op.batch_alter_table("provider_runs") as batch:
        batch.drop_index("ix_provider_runs_workspace_id_created_at")
        batch.drop_index("ix_provider_runs_request_id")
        batch.drop_constraint("uq_provider_runs_idempotency_key", type_="unique")
        batch.drop_constraint("fk_provider_runs_user_id_users", type_="foreignkey")
        for column in (
            "idempotency_key",
            "source",
            "price_status",
            "price_version",
            "unit_count",
            "tokens_estimated",
            "token_thinking",
            "token_cached",
            "attempt",
            "trace_id",
            "request_id",
            "user_id",
        ):
            batch.drop_column(column)
