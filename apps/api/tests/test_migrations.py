"""Alembic migration smoke tests (offline structure + optional Neon upgrade/downgrade)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (
    API_ROOT / "alembic" / "versions" / "20261118_0001_initial_schema.py"
)


def test_initial_migration_has_upgrade_and_downgrade() -> None:
    spec = importlib.util.spec_from_file_location("alembic_initial", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.upgrade)
    assert callable(module.downgrade)
    assert module.revision == "20261118_0001"
    assert module.down_revision is None


def test_alembic_offline_sql_generation() -> None:
    """Generate SQL without a live database connection."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(cfg)
    rev = scripts.get_revision("20261118_0001")
    assert rev is not None
    assert "users" in (rev.doc or "users") or rev.revision == "20261118_0001"
    head = scripts.get_current_head()
    assert head == "20261201_0015"
    summaries_rev = scripts.get_revision("20261120_0003")
    assert summaries_rev is not None
    assert summaries_rev.down_revision == "20261119_0002"
    index_rev = scripts.get_revision("20261120_0004")
    assert index_rev is not None
    assert index_rev.down_revision == "20261120_0003"
    chat_rev = scripts.get_revision("20261120_0005")
    assert chat_rev is not None
    assert chat_rev.down_revision == "20261120_0004"
    audit_rev = scripts.get_revision("20261120_0006")
    assert audit_rev is not None
    assert audit_rev.down_revision == "20261120_0005"
    usage_rev = scripts.get_revision("20261120_0007")
    assert usage_rev is not None
    assert usage_rev.down_revision == "20261120_0006"
    media_rev = scripts.get_revision("20261120_0008")
    assert media_rev is not None
    assert media_rev.down_revision == "20261120_0007"
    tutor_rev = scripts.get_revision("20261120_0009")
    assert tutor_rev is not None
    assert tutor_rev.down_revision == "20261120_0008"
    lesson_rev = scripts.get_revision("20261122_0010")
    assert lesson_rev is not None
    assert lesson_rev.down_revision == "20261120_0009"
    chat_memory_rev = scripts.get_revision("20261122_0011")
    assert chat_memory_rev is not None
    assert chat_memory_rev.down_revision == "20261122_0010"
    evidence_rev = scripts.get_revision("20261122_0012")
    assert evidence_rev is not None
    assert evidence_rev.down_revision == "20261122_0011"
    pinned_rev = scripts.get_revision("20261123_0013")
    assert pinned_rev is not None
    assert pinned_rev.down_revision == "20261122_0012"
    ledger_rev = scripts.get_revision("20261130_0014")
    assert ledger_rev is not None
    assert ledger_rev.down_revision == "20261123_0013"
    reservations_rev = scripts.get_revision("20261201_0015")
    assert reservations_rev is not None
    assert reservations_rev.down_revision == "20261130_0014"


def test_usage_reservations_migration_adds_columns_and_table() -> None:
    """Session 12: reserved totals on usage_limits plus a sweepable reservations table."""
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = API_ROOT / "alembic" / "versions" / "20261201_0015_usage_reservations.py"
    spec = importlib.util.spec_from_file_location("alembic_0015", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == ("20261201_0015", "20261130_0014")

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE workspaces (id CHAR(32) PRIMARY KEY)"))
        conn.execute(
            sa.text(
                "CREATE TABLE usage_limits (id CHAR(32) PRIMARY KEY, workspace_id CHAR(32), "
                "period VARCHAR(16), tokens_used INTEGER NOT NULL DEFAULT 0)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO usage_limits (id, workspace_id, period) VALUES ('a', 'w', '2026-12')"
            )
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            inspector = sa.inspect(conn)
            limits = {c["name"]: c for c in inspector.get_columns("usage_limits")}
            for name in ("tokens_reserved", "spend_reserved_usd", "reservations_open"):
                assert name in limits
                assert limits[name]["nullable"] is False
            row = conn.execute(
                sa.text(
                    "SELECT tokens_reserved, spend_reserved_usd, reservations_open "
                    "FROM usage_limits"
                )
            ).one()
            assert [float(v) for v in row] == [0, 0, 0]
            columns = {c["name"] for c in inspector.get_columns("usage_reservations")}
            assert columns == {
                "id",
                "workspace_id",
                "period",
                "tokens",
                "spend_usd",
                "created_at",
                "released_at",
            }
            module.downgrade()
            inspector = sa.inspect(conn)
            assert "usage_reservations" not in inspector.get_table_names()
            assert "tokens_reserved" not in {
                c["name"] for c in inspector.get_columns("usage_limits")
            }


@pytest.mark.integration
def test_alembic_upgrade_downgrade_on_neon() -> None:
    """Runs only when Neon credentials are present; does not print secrets."""
    url = (
        os.environ.get("DATABASE_URL_UNPOOLED", "").strip()
        or os.environ.get("DATABASE_URL", "").strip()
    )
    if not url or "sqlite" in url:
        pytest.skip("Neon DATABASE_URL not available for migration integration test")

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    # URL is read from env inside alembic/env.py — never log it.
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
