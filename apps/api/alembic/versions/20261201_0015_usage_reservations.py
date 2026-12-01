"""Budget pre-check: reserved token/spend totals on usage_limits and a reservations table.

Revision ID: 20261201_0015
Revises: 20261130_0014
Create Date: 2026-12-01

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261201_0015"
down_revision: str | None = "20261130_0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUID = sa.Uuid(as_uuid=True)


def upgrade() -> None:
    with op.batch_alter_table("usage_limits") as batch:
        batch.add_column(
            sa.Column("tokens_reserved", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        batch.add_column(
            sa.Column(
                "spend_reserved_usd",
                sa.Numeric(12, 6),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch.add_column(
            sa.Column(
                "reservations_open", sa.Integer(), nullable=False, server_default=sa.text("0")
            )
        )

    op.create_table(
        "usage_reservations",
        sa.Column("id", _GUID, primary_key=True),
        sa.Column(
            "workspace_id",
            _GUID,
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("period", sa.String(16), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("spend_usd", sa.Numeric(12, 6), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_usage_reservations_workspace_id", "usage_reservations", ["workspace_id"]
    )
    op.create_index(
        "ix_usage_reservations_open", "usage_reservations", ["released_at", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_usage_reservations_open", table_name="usage_reservations")
    op.drop_index("ix_usage_reservations_workspace_id", table_name="usage_reservations")
    op.drop_table("usage_reservations")
    with op.batch_alter_table("usage_limits") as batch:
        batch.drop_column("reservations_open")
        batch.drop_column("spend_reserved_usd")
        batch.drop_column("tokens_reserved")
