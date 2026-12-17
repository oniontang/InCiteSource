"""Ordered SQLite upgrades shared by every application entry point."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .baseline import ensure_baseline
from .indexes import ensure_indexes
from .maintenance import backfill_doc_types, needs_repair, repair_collections


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[AsyncConnection], Awaitable[None]]


MIGRATIONS = (
    Migration(1, "legacy_baseline", ensure_baseline),
    Migration(2, "lookup_and_repair_indexes", ensure_indexes),
)

_HISTORY = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    schema_cookie INTEGER
)
"""


async def _history(conn: AsyncConnection) -> tuple[int, int | None]:
    exists = await conn.scalar(text(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ))
    if not exists:
        return 0, None
    rows = (await conn.exec_driver_sql(
        "SELECT version, name, schema_cookie FROM schema_migrations ORDER BY version"
    )).all()
    expected = [(m.version, m.name) for m in MIGRATIONS]
    if [(r.version, r.name) for r in rows] != expected[:len(rows)]:
        raise RuntimeError("Database migration history is newer than or incompatible with this build")
    return len(rows), rows[-1].schema_cookie if rows else None


async def _current(conn: AsyncConnection) -> bool:
    count, cookie = await _history(conn)
    if count != len(MIGRATIONS) or cookie != await conn.scalar(text("PRAGMA schema_version")):
        return False
    return not await needs_repair(conn)


async def migrate(engine: AsyncEngine) -> None:
    # Register mappings even on a new process opening an up-to-date library.
    from ..agent import models as _agent_models  # noqa: F401
    from ..activity import models as _activity_models  # noqa: F401

    async with engine.connect() as conn:
        # A read-only snapshot avoids taking SQLite's writer lock on normal startup.
        await conn.exec_driver_sql("BEGIN")
        if await _current(conn):
            return
        await conn.rollback()

        # sqlite3 legacy transaction mode does not begin a transaction for DDL.
        # Lock before re-reading history so racing startup processes serialize.
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
        if await _current(conn):
            return  # Another initializer completed the upgrade while we waited.
        count, cookie = await _history(conn)
        if count == 0:
            await conn.exec_driver_sql(_HISTORY)
        elif cookie != await conn.scalar(text("PRAGMA schema_version")):
            # External DDL (e.g. importing an old table) can invalidate the
            # baseline. Only repeat additive repairs, never data migrations.
            await ensure_baseline(conn)
            if count >= 2:
                await ensure_indexes(conn)
        for step in MIGRATIONS[count:]:
            await step.apply(conn)
            await conn.execute(
                text("INSERT INTO schema_migrations (version, name) VALUES (:version, :name)"),
                {"version": step.version, "name": step.name},
            )
        await repair_collections(conn)
        await backfill_doc_types(conn)
        await conn.execute(
            text("UPDATE schema_migrations SET schema_cookie=:cookie WHERE version=:version"),
            {"cookie": await conn.scalar(text("PRAGMA schema_version")),
             "version": MIGRATIONS[-1].version},
        )
        await conn.commit()
