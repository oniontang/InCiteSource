"""Exercise real SQLite DDL, locking and rollback across independent pools."""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import event

from app import migrations
from app.db import ensure_schema, init_db, make_engine, open_database


def history(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()


def test_versions_are_append_only():
    steps = migrations.MIGRATIONS
    assert [step.version for step in steps] == list(range(1, len(steps) + 1))
    assert len({step.name for step in steps}) == len(steps)
    assert [(s.version, s.name) for s in steps[:2]] == [
        (1, "legacy_baseline"), (2, "lookup_and_repair_indexes")
    ]


async def test_current_library_skips_writes_and_old_patches(tmp_path):
    path = tmp_path / "db.sqlite"
    async with open_database(path) as engine:
        before = history(path)
        statements = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.strip().upper())

        await ensure_schema(engine)
        assert statements
        assert all(s.startswith(("SELECT", "PRAGMA SCHEMA_VERSION")) or s == "BEGIN"
                   for s in statements)
        assert history(path) == before


async def test_parallel_start_applies_once(tmp_path, monkeypatch):
    path = tmp_path / "concurrent.db"
    calls = []

    async def record(conn):
        calls.append(1)
        await asyncio.sleep(0.05)

    step = migrations.Migration(len(migrations.MIGRATIONS) + 1, "probe", record)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    engines = [make_engine(path) for _ in range(3)]
    try:
        await asyncio.gather(*(init_db(engine) for engine in engines))
        assert calls == [1]
        assert [(v, name) for v, name, _ in history(path)] == [
            (m.version, m.name) for m in migrations.MIGRATIONS
        ]
    finally:
        await asyncio.gather(*(engine.dispose() for engine in engines))


async def test_failure_rolls_back_pending_batch_including_ddl_then_retries(tmp_path, monkeypatch):
    path = tmp_path / "retry.db"
    async with open_database(path) as engine:
        before = history(path)
        fail = True

        async def create(conn):
            await conn.exec_driver_sql("CREATE TABLE migration_probe (value INTEGER)")

        async def fill(conn):
            await conn.exec_driver_sql("INSERT INTO migration_probe VALUES (7)")
            if fail:
                raise RuntimeError("interrupted")

        steps = (*migrations.MIGRATIONS,
                 migrations.Migration(len(before) + 1, "create_probe", create),
                 migrations.Migration(len(before) + 2, "fill_probe", fill))
        monkeypatch.setattr(migrations, "MIGRATIONS", steps)
        with pytest.raises(RuntimeError, match="interrupted"):
            await init_db(engine)
        assert history(path) == before
        with closing(sqlite3.connect(path)) as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='migration_probe'").fetchall()
        fail = False
        await init_db(engine)
        await ensure_schema(engine)
        assert len(history(path)) == len(steps)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT * FROM migration_probe").fetchall() == [(7,)]


@pytest.mark.parametrize("change", [
    "INSERT INTO schema_migrations(version, name) VALUES (999, 'future')",
    "DELETE FROM schema_migrations WHERE version=1",
    "UPDATE schema_migrations SET name='other' WHERE version=1",
])
async def test_refuses_unknown_or_divergent_history(tmp_path, change):
    path = tmp_path / "unknown.db"
    async with open_database(path) as engine:
        with closing(sqlite3.connect(path)) as db:
            db.execute(change)
            db.commit()
        before = history(path)
        with pytest.raises(RuntimeError, match="migration history"):
            await init_db(engine)
        assert history(path) == before


async def test_repair_after_external_ddl_does_not_replay_history(tmp_path):
    path = tmp_path / "repair.db"
    async with open_database(path) as engine:
        before = history(path)
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP INDEX ix_agent_notes_task_id")
        await init_db(engine)
        assert history(path) == before
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT 1 FROM sqlite_master WHERE name='ix_agent_notes_task_id'").fetchone()


async def test_failed_first_upgrade_leaves_original_database_intact(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);
            INSERT INTO collections VALUES ('1', 'Original');
        """)

    async def abort(conn):
        raise RuntimeError("stop after baseline")

    step = migrations.Migration(len(migrations.MIGRATIONS) + 1, "abort", abort)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
        with pytest.raises(RuntimeError, match="stop after baseline"):
            async with open_database(path):
                pytest.fail("failed upgrade should not yield an engine")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM collections").fetchall() == [("1", "Original")]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("collections",)
        ]
    async with open_database(path):
        assert len(history(path)) == len(migrations.MIGRATIONS)
