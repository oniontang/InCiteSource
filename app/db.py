from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .migrations import migrate


def make_engine(db_path: Path) -> AsyncEngine:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path.as_posix()}", future=True
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):  # noqa: ANN001
        dbapi_connection.run_async(_configure_sqlite)

    return engine


async def _configure_sqlite(connection) -> None:
    async with connection.execute("PRAGMA busy_timeout=5000"):
        pass
    # Two brand-new connections switching journal mode can get SQLITE_BUSY
    # immediately despite busy_timeout. Retry only this step, before any DDL.
    for attempt in range(6):
        try:
            async with connection.execute("PRAGMA journal_mode=WAL"):
                pass
            break
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or attempt == 5:
                raise
            await asyncio.sleep(0.01 * 2**attempt)
    async with connection.execute("PRAGMA foreign_keys=ON"):
        pass


@asynccontextmanager
async def open_database(db_path: Path) -> AsyncIterator[AsyncEngine]:
    """Own an initialized engine for a command, including failed startup."""
    engine = make_engine(db_path)
    try:
        await init_db(engine)
        yield engine
    finally:
        await engine.dispose()


def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    """Upgrade a fresh or existing library before its first session."""
    await migrate(engine)


async def ensure_schema(engine: AsyncEngine) -> None:
    """Shared Web and MCP startup entry point."""
    await init_db(engine)
