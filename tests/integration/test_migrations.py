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

HEAD = "0011_personas_metrics"

PHASE1_TABLES = {
    "users",
    "app_settings",
    "secrets",
    "timeframes",
    "ohlcv_bars",
    "ohlcv_coverage",
    "fetch_log",
}
PHASE2_TABLES = {"indicators"}
PHASE3_TABLES = {"chart_states", "annotations", "annotation_events", "chart_indicators", "symbols"}
PHASE4_TABLES = {"llm_models", "model_uses"}
PHASE5_TABLES = {"chat_sessions", "chat_messages", "chat_tool_results", "chat_blocks"}
PHASE6_TABLES = {
    "attachments",
    "image_readings",
    "lessons",
    "lesson_items",
    "lesson_attachments",
}
PHASE7_TABLES = {
    "reflection_runs",
    "proposals",
    "best_practices",
    "best_practice_versions",
    "memory_links",
    "turn_metrics",
}
PHASE8_TABLES = {
    "skills",
    "skill_versions",
    "skill_examples",
    "skill_test_runs",
    "skill_builder_runs",
}
PHASE9_TABLES = {"personas"}


def test_upgrade_creates_exactly_phase1_tables(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "m.db")
    try:
        migrations.upgrade(engine)
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) == (
                PHASE1_TABLES
                | PHASE2_TABLES
                | PHASE3_TABLES
                | PHASE4_TABLES
                | PHASE5_TABLES
                | PHASE6_TABLES
                | PHASE7_TABLES
                | PHASE8_TABLES
                | PHASE9_TABLES
                | {"alembic_version"}
            )
            version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
        assert version == HEAD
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
    assert script.get_heads() == [HEAD]


def test_pragmas_applied(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "p.db")
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
    finally:
        engine.dispose()


def test_session_epoch_migration_round_trip(tmp_path: Path) -> None:
    """0002 adds users.session_epoch on top of an existing 0001 database and removes it again."""
    engine = make_engine(tmp_path / "e.db")
    try:
        migrations.upgrade(engine, "0001_phase1_core")
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO users (username, password_hash, created_at, failed_logins) "
                "VALUES ('admin', 'x', '2026-01-01 00:00:00', 0)"
            )
        migrations.upgrade(engine)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT session_epoch FROM users").scalar() == 0
        migrations.downgrade(engine, "0001_phase1_core")
        with engine.connect() as conn:
            columns = {c["name"] for c in inspect(conn).get_columns("users")}
            assert "session_epoch" not in columns
            assert conn.exec_driver_sql("SELECT username FROM users").scalar() == "admin"
    finally:
        engine.dispose()


def test_timeframe_check_lists_match_markets_constants(tmp_path: Path) -> None:
    """The migration's CHECK lists equal the constants the model builds from."""
    from app.core.markets import TIMEFRAME_SOURCES, TIMEFRAME_UNITS

    engine = make_engine(tmp_path / "c.db")
    try:
        migrations.upgrade(engine)
        with engine.connect() as conn:
            ddl = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name = 'timeframes'"
            ).scalar()
        assert f"source IN ({', '.join(repr(v) for v in TIMEFRAME_SOURCES)})" in ddl
        assert f"unit IN ({', '.join(repr(v) for v in TIMEFRAME_UNITS)})" in ddl
    finally:
        engine.dispose()


def test_personas_migration_keeps_existing_rows(tmp_path: Path) -> None:
    """0011 on a database at 0010 with data: rows survive, old chats get the default persona."""
    engine = make_engine(tmp_path / "p9.db")
    now = "2026-12-01 10:00:00"
    try:
        migrations.upgrade(engine, "0010_skills")
        with engine.begin() as conn:
            run = conn.exec_driver_sql
            run(
                "INSERT INTO users (id, username, password_hash, created_at, failed_logins)"
                " VALUES (1, 'admin', 'x', ?, 0)",
                (now,),
            )
            run(
                "INSERT INTO chat_sessions (id, user_id, title, created_at, updated_at)"
                " VALUES ('s1', 1, 'Old chat', ?, ?)",
                (now, now),
            )
            run(
                "INSERT INTO chat_messages (id, session_id, seq, role, status, content,"
                " image_attached, model_provider, model_slug, created_at) VALUES"
                " ('m1', 's1', 1, 'assistant', 'complete', 'brief', 0, 'chatgpt_plan',"
                " 'gpt-x', ?)",
                (now,),
            )
            run(
                "INSERT INTO turn_metrics (message_id, proposed, accepted, created_at,"
                " updated_at) VALUES ('m1', 3, 2, ?, ?)",
                (now, now),
            )
            run(
                "INSERT INTO best_practices (id, title, scope, created_at, updated_at)"
                " VALUES ('b1', 'Old practice', '{}', ?, ?)",
                (now, now),
            )
        migrations.upgrade(engine)
        with engine.connect() as conn:
            one = conn.exec_driver_sql
            assert one("SELECT id FROM personas WHERE is_default = 1").all() == [
                ("persona-default",)
            ]
            assert one("SELECT title, persona_id FROM chat_sessions").all() == [
                ("Old chat", "persona-default")
            ]
            # Who wrote an old answer was not recorded: it stays NULL, not guessed.
            assert one(
                "SELECT content, model_slug, persona_id, agent FROM chat_messages"
            ).all() == [("brief", "gpt-x", None, None)]
            assert one("SELECT proposed, accepted, persona_id FROM turn_metrics").all() == [
                (3, 2, None)
            ]
            assert one("SELECT title, persona_scope FROM best_practices").all() == [
                ("Old practice", None)
            ]
            assert one("PRAGMA foreign_key_check").all() == []
        migrations.downgrade(engine, "0010_skills")
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM chat_messages").scalar() == 1
            assert conn.exec_driver_sql("SELECT count(*) FROM turn_metrics").scalar() == 1
    finally:
        engine.dispose()
