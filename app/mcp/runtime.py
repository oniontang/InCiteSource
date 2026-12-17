"""Connection identity, console bridge and database sessions."""

from __future__ import annotations

import asyncio
import logging
import contextvars
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.agent import external as _external
from app.config import get_settings
from app.db import ensure_schema, make_engine, session_factory
from app.index import collections as _collections


@dataclass(frozen=True)
class Bridge:
    """In-process caller (the built-in console agent) using the MCP tools.

    The console has its own database session, run id and resources root; the
    MCP tool bodies must use those instead of opening a fresh engine from
    settings. External MCP clients never set this, so their behavior is
    unchanged.
    """

    session: AsyncSession
    session_id: str | None = None
    resources_root: Path | None = None


_BRIDGE: contextvars.ContextVar[Bridge | None] = contextvars.ContextVar(
    "incite_mcp_bridge", default=None
)


@contextmanager
def bridge(
    session: AsyncSession,
    session_id: str | None = None,
    resources_root: Path | None = None,
):
    token = _BRIDGE.set(
        Bridge(session=session, session_id=session_id, resources_root=resources_root)
    )
    try:
        yield
    finally:
        _BRIDGE.reset(token)


def _bridge() -> Bridge | None:
    return _BRIDGE.get()


def _log_session_id(ctx: Context | None) -> str | None:
    """Session id for activity rows: the connection's, else the console run's."""
    bridged = _bridge()
    if bridged is not None and bridged.session_id:
        return bridged.session_id
    return _session_id(ctx)


def _session_id(ctx: Context | None) -> str | None:
    """Server-assigned id for the caller's MCP connection.

    Stored in ``Connection.state``, the SDK's documented per-connection
    scratch dict (it persists across requests on the same connection and is
    fresh for a new one). This is the only identity signal a client cannot
    forge — but it identifies a *connection*, not a model.
    """
    if ctx is None:
        return None
    try:
        connection = ctx.session._connection
    except Exception:
        return None
    state = getattr(connection, "state", None)
    if not isinstance(state, dict):
        # Test doubles / SDK versions without Connection.state.
        state = connection.__dict__
    existing = state.get("incite_session_id")
    if existing:
        return existing
    assigned = uuid.uuid4().hex
    try:
        state["incite_session_id"] = assigned
    except Exception:
        return None
    return assigned


async def _task_id_for(
    db: AsyncSession, ctx: Context | None, explicit: str, question: str = ""
) -> str | None:
    """Task an external write belongs to: explicit, else the session's task.

    The console (bridge) has no activity-layer task of its own, so it keeps
    whatever the caller passed. For an external connection this makes reads,
    notes and errata land on the 任务 page without the agent having to repeat
    task_id on every call.
    """
    if explicit:
        return explicit
    if _bridge() is not None:
        return None
    return await _external.session_task_id(
        db,
        session_id=_log_session_id(ctx),
        client=_client_name(ctx),
        question=question,
    )


def _client_name(ctx: Context | None) -> str | None:
    """The client's self-declared name from the MCP handshake.

    Unverified: any client may claim any name, and SDKs default it to
    "mcp". Used only as a fallback when the caller omits `author`.
    """
    if ctx is None:
        return None
    try:
        params = ctx.session.client_params
    except Exception:
        return None
    if params is None or params.client_info is None:
        return None
    return params.client_info.name or None


class EngineCache:
    """One pool per database path, owned by one MCP lifespan."""

    def __init__(self) -> None:
        self._engines: dict[Path, AsyncEngine] = {}
        self._lock = asyncio.Lock()

    async def get(self, db_path: Path) -> AsyncEngine:
        key = Path(db_path).resolve()
        async with self._lock:
            if key in self._engines:
                return self._engines[key]
            engine = make_engine(key)
            try:
                await ensure_schema(engine)
                try:
                    await _external.backfill_external_tasks(engine)
                except Exception:
                    pass  # Best effort, independent of schema readiness.
            except BaseException:
                await engine.dispose()
                raise
            self._engines[key] = engine
            return engine

    async def dispose(self) -> None:
        async with self._lock:
            engines, self._engines = self._engines, {}
        for engine in engines.values():
            try:
                await engine.dispose()
            except Exception:
                logging.getLogger(__name__).exception("Cannot dispose MCP database engine")


_CACHE: contextvars.ContextVar[EngineCache | None] = contextvars.ContextVar(
    "incite_mcp_engines", default=None
)


@asynccontextmanager
async def engine_scope():
    """Child tool tasks inherit this server's cache, never another server's."""
    cache = EngineCache()
    token = _CACHE.set(cache)
    try:
        yield cache
    finally:
        _CACHE.reset(token)
        await cache.dispose()


@asynccontextmanager
async def engine_for(db_path: Path):
    """Borrow a server pool, or clean up after a standalone tool call."""
    cache = _CACHE.get()
    if cache is not None:
        yield await cache.get(db_path)
    else:
        async with engine_scope() as local:
            yield await local.get(db_path)


async def dispose_cached_engines() -> None:
    """Release only pools in the current scope."""
    cache = _CACHE.get()
    if cache is not None:
        await cache.dispose()


async def _with_db(
    fn: Callable[[AsyncSession], Awaitable[Any]],
) -> Any:
    bridged = _bridge()
    if bridged is not None:
        db = bridged.session
        try:
            result = await fn(db)
        except _collections.CollectionNotFound as exc:
            await _safe_rollback(db)
            raise ToolError(str(exc)) from exc
        except Exception:
            await _safe_rollback(db)
            raise
        await db.commit()
        return result

    async with _session() as db:
        try:
            result = await fn(db)
        except _collections.CollectionNotFound as exc:
            raise ToolError(str(exc)) from exc
        # Side-effect tools (read_section auto-logging, activity_write)
        # only flush; without this commit the session close rolls the
        # writes back and the activity log silently loses rows.
        await db.commit()
        return result


async def _safe_rollback(db: AsyncSession) -> None:
    """Never let cleanup hide the tool's real exception."""
    try:
        await db.rollback()
    except Exception:
        pass


def _tool_error(exc: Exception) -> ToolError:
    """Turn a library-level error into something the agent can act on.

    Any exception the SDK does not recognise reaches the agent as the bare
    "Error executing tool <name>". CollectionNotFound's value is its
    listing of valid collections, so that text must survive the boundary.
    """
    return ToolError(str(exc))


@asynccontextmanager
async def _session():
    """The console owns its session. Standalone callers own a short session."""
    bridged = _bridge()
    if bridged is not None:
        yield bridged.session
        return
    async with engine_for(get_settings().incite_db_path) as engine:
        async with session_factory(engine)() as db:
            yield db
