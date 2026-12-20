"""alembic upgrade head and downgrade base on a temp DB, and model parity."""

from __future__ import annotations

from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from app.db import migrations
from app.db.base import Base
from app.db.session import make_engine

PHASE1_TABLES = {
    "users",
    "app_settings",
    "secrets",
    "timeframes",
    "ohlcv_bars",
    "ohlcv_coverage",
    "fetch_log",
}


def test_upgrade_creates_exactly_phase1_tables(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "m.db")
    try:
        migrations.upgrade(engine)
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) == PHASE1_TABLES | {"alembic_version"}
            version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
        assert version == "0001_phase1_core"
    finally:
        engine.dispose()


def test_migration_matches_models(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "m.db")
    try:
        migrations.upgrade(engine)
        with engine.connect() as conn:
            context = MigrationContext.configure(
                conn, opts={"compare_type": True, "compare_server_default": True}
            )
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


def test_downgrade_base_removes_everything(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "m.db")
    try:
        migrations.upgrade(engine)
        migrations.downgrade(engine, "base")
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) == {"alembic_version"}
        migrations.upgrade(engine)  # and back up again cleanly
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) >= PHASE1_TABLES
    finally:
        engine.dispose()


def test_single_head() -> None:
    script = ScriptDirectory.from_config(migrations.alembic_config())
    assert script.get_heads() == ["0001_phase1_core"]


def test_pragmas_applied(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "p.db")
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
    finally:
        engine.dispose()
