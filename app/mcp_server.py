"""MCP server and tool definitions.

``INCITE_TOOLS=default|full`` picks the tool surface only for the server
that ``main()`` starts: ``build_server(_active_profile())``. The module-level
``server`` is always the complete (full) surface and is what the built-in
console and tests use in-process; import it to call tools, but do not run it
as the outside-facing server — start ``build_server(_active_profile())``
instead.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import functools
import logging
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import __version__
from .agent import external as _external
from .agent.call_guard import REPLAY_NOTE, guard_for
from .agent.instructions import FULL_INSTRUCTIONS, instructions_for
from .bindguard import enforce_bind_host
from .config import get_settings
from .db import ensure_schema, make_engine, session_factory
from .index import activity as _activity
from .index import collections as _collections
from .index.activity import Erratum, Task, UsageLog
from .index.ask import ask_question
from .index.documents import library_overview as _library_overview
from .index.documents import get_document as _get_document
from .index.documents import get_toc as _get_toc
from .index.documents import list_documents as _list_documents
from .index.fts import scoped_search
from .index.overview import overview as _overview
from .index import resources as _resources
from .index.sections import read_section as _read_section
from .models import AgentNote, Chunk, Document, TocNode

logger = logging.getLogger(__name__)

PROFILE_DEFAULT = "default"
PROFILE_FULL = "full"
_PROFILES = {PROFILE_DEFAULT, PROFILE_FULL}
# Warn once per process about an unknown INCITE_TOOLS value.
_INVALID_PROFILE_WARNED = False

# The 14-tool surface advertised to external agents by default. Everything
# else is still implemented and reachable through the ``full`` profile.
# 2026-11-28: ingest, verification and self-correction joined the default
# surface — an agent asked to "ingest these files" could not, and had to
# reach REST/CLI, which lost its identity.
DEFAULT_TOOLS: frozenset[str] = frozenset({
    "library_overview",
    "list_documents",
    "get_document",
    "search",
    "get_toc",
    "read_section",
    "add_note",
    "note_update",
    "mark_used",
    "activity_write",
    "propose_ops",
    "ingest_path",
    "ingest_paths",
    "get_ingest",
})

# (tool name, function, profile required to expose it). Filled while the
# module imports; read only after import has finished.
_REGISTRY: list[tuple[str, Callable[..., Any], str]] = []

SERVER_DESCRIPTION = (
    "InCiteSource: a local-first AI memory over your documents, with TOC "
    "sections, cited search, extractive answers, and agent hand-off notes."
)

# Module-level server: always the complete surface. The built-in console
# (``app.agent.surface``) and tests call this instance; the outside-facing
# lifecycle is ``main()``, which starts ``build_server(_active_profile())``.
@asynccontextmanager
async def _ingest_lifespan(server: "MCPServer"):
    """Reconcile stale ingest jobs at startup and drain the queue at exit.

    Without this, an MCP-only deployment (no web server running) would leave
    a job claimed before the last shutdown in ``parsing`` forever. Errors must
    not stop the server from starting.
    """
    from .ingest import jobs as _jobs

    settings = get_settings()
    try:
        cached = await _get_cached_engine(settings.incite_db_path)
        await _jobs.reconcile_jobs(
            cached.engine,
            db_path=settings.incite_db_path,
            data_dir=settings.incite_data_dir,
        )
    except Exception:
        logger.exception("ingest job reconciliation failed")
    try:
        yield
    finally:
        # Children are detached and own their rows, so disposing the pool
        # here cannot interrupt an ingest; it just releases connections.
        await dispose_cached_engines()


server = MCPServer(
    "incite",
    title="InCiteSource",
    description=SERVER_DESCRIPTION,
    instructions=FULL_INSTRUCTIONS,
    version=__version__,
    lifespan=_ingest_lifespan,
)


def _active_profile() -> str:
    """Profile selected by ``INCITE_TOOLS``; unknown values mean default."""
    global _INVALID_PROFILE_WARNED
    value = (get_settings().incite_tools or PROFILE_DEFAULT).strip().lower()
    if value not in _PROFILES:
        if not _INVALID_PROFILE_WARNED:
            _INVALID_PROFILE_WARNED = True
            logger.warning("未知 INCITE_TOOLS 值 %r，已回落到 default", value)
        return PROFILE_DEFAULT
    return value


def tool(*, name: str | None = None, profile: str = PROFILE_DEFAULT):
    """Register a tool in the module server and the profile registry."""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        tool_name = name or fn.__name__
        _REGISTRY.append((tool_name, fn, profile))
        server.tool(tool_name)(fn)
        return fn

    return deco


def build_server(profile: str) -> MCPServer:
    """Build a server exposing the tools of ``profile`` (default or full)."""
    profile = (profile or PROFILE_DEFAULT).strip().lower()
    if profile not in _PROFILES:
        profile = PROFILE_DEFAULT
    srv = MCPServer(
        "incite",
        title="InCiteSource",
        description=SERVER_DESCRIPTION,
        instructions=instructions_for(profile),
        version=__version__,
        lifespan=_ingest_lifespan,
    )
    for tool_name, fn, required in _REGISTRY:
        if profile == PROFILE_FULL or required == PROFILE_DEFAULT:
            srv.tool(tool_name)(fn)
    return srv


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


def observed(fn):
    """Record one MCP tool call in the connection's console run.

    The run is opened on the first observed call (or by ``run_start``) and
    every call appends ``tool_call`` + ``tool_result`` steps, the same shape
    the built-in loop writes. Recording is best-effort: a broken console
    write must never fail the retrieval the agent actually asked for.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        if _bridge() is not None:
            # In-process console call: the runner records the steps itself.
            return await fn(*args, **kwargs)
        ctx = kwargs.get("ctx")
        session_id = _session_id(ctx)
        if not session_id:
            # In-process tool calls (tests, nested use) have no connection
            # identity, so there is nothing to attribute the call to.
            return await fn(*args, **kwargs)
        client = _client_name(ctx)
        call_args = {key: value for key, value in kwargs.items() if key != "ctx"}
        settings = get_settings()
        # Open the run *before* the tool body: the body stamps task_id on its
        # activity rows, and the run owns the task the call belongs to.
        try:
            await _external.ensure_run(
                settings,
                session_id=session_id,
                client=client,
                tool=fn.__name__,
                args=call_args,
            )
        except Exception:
            pass
        guard = guard_for(
            str(settings.incite_db_path), session_id, max_entries=64
        )
        replay = guard.replay(fn.__name__, call_args)
        if replay is not None:
            # Same policy as the built-in loop: the call still appears in the
            # console timeline, but the tool does not run a second time.
            replay["note"] = REPLAY_NOTE
            try:
                await _external.record_call(
                    settings,
                    session_id=session_id,
                    client=client,
                    tool=fn.__name__,
                    args=call_args,
                    result=replay,
                    elapsed_ms=0,
                )
            except Exception:
                pass
            return replay

        started = time.monotonic()
        try:
            result = await fn(*args, **kwargs)
        except Exception as exc:
            try:
                await _external.record_call(
                    settings,
                    session_id=session_id,
                    client=client,
                    tool=fn.__name__,
                    args=call_args,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:
                pass
            raise
        guard.remember(fn.__name__, call_args, result)
        try:
            await _external.record_call(
                settings,
                session_id=session_id,
                client=client,
                tool=fn.__name__,
                args=call_args,
                result=result,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:
            pass
        return result

    return wrapper


# ── process-level engine cache ────────────────────────────────────────────
#
# Every MCP tool used to call make_engine() + ensure_schema() and then
# dispose() the engine on the way out. That creates a fresh connection pool
# and re-runs the whole idempotent migration/backfill sweep (create_all,
# FTS DDL, several column-ALTER patches) for a single tool call. The web app
# already keeps one engine for the process lifetime (app.state.search_engine);
# the MCP server should do the same. One engine per database path, schema
# ensured once, disposed only at shutdown (or via dispose_cached_engines() in
# tests). Behaviour is identical — ensure_schema is idempotent and the pool is
# safe to share across coroutines on one event loop.
_ENGINE_CACHE: dict[str, "_CachedEngine"] = {}
_ENGINE_LOCK = asyncio.Lock()


@dataclass
class _CachedEngine:
    engine: Any
    schema_ready: bool = False


async def _get_cached_engine(db_path: Path) -> "_CachedEngine":
    key = str(Path(db_path).resolve())
    async with _ENGINE_LOCK:
        entry = _ENGINE_CACHE.get(key)
        if entry is None:
            entry = _CachedEngine(engine=make_engine(db_path))
            _ENGINE_CACHE[key] = entry
        if not entry.schema_ready:
            await ensure_schema(entry.engine)
            try:
                await _external.backfill_external_tasks(entry.engine)
            except Exception:
                pass
            entry.schema_ready = True
        return entry


async def dispose_cached_engines() -> None:
    """Drop and dispose every cached engine (process shutdown, or tests).

    Safe to call repeatedly; the next tool call transparently rebuilds.
    """
    async with _ENGINE_LOCK:
        entries = list(_ENGINE_CACHE.values())
        _ENGINE_CACHE.clear()
    for entry in entries:
        try:
            await entry.engine.dispose()
        except Exception:
            pass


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

    settings = get_settings()
    cached = await _get_cached_engine(settings.incite_db_path)
    async with session_factory(cached.engine)() as db:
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


@tool()
@observed
async def library_overview(ctx: Context | None = None) -> dict:
    """Show document counts, type distribution, recent documents, and the
    collection (topic area) distribution."""
    return await _with_db(_library_overview)


@tool(profile=PROFILE_FULL)
@observed
async def overview(
    query: str = "",
    doc_ids: list[str] | None = None,
    limit: int = 10,
    ctx: Context | None = None,
) -> dict:
    """One compact overview of several documents: summary, keywords and top headings."""
    return await _with_db(
        lambda db: _overview(db, query=query, doc_ids=doc_ids or [], limit=limit)
    )


@tool(profile=PROFILE_FULL)
@observed
async def list_collections(ctx: Context | None = None) -> dict:
    """List the library's topic collections, with the description agents
    use to decide where a request belongs, and the unfiled document count.

    Call this first when a request is about a specific topic, then pass
    ``collection=`` (id or exact name) to search(), ask(), or
    list_documents(). A collection whose description is empty carries
    ``description_missing: true`` — its name is all you have to go on.
    """
    async def _run(db: AsyncSession) -> dict:
        rows = await _collections.list_collections(db)
        for row in rows:
            if not row["description"]:
                row["description_missing"] = True
        return {
            "collections": rows,
            "unassigned_doc_count": await _collections.unassigned_doc_count(db),
        }

    return await _with_db(_run)


@tool()
@observed
async def list_documents(
    query: str = "",
    doc_type: str = "",
    limit: int = 20,
    collection: str = "",
    ctx: Context | None = None,
) -> list[dict]:
    """List documents, optionally filtered by title/filename, doc_type, or
    collection (topic area id/name, or "unassigned")."""
    return await _with_db(
        lambda db: _list_documents(
            db, query=query, doc_type=doc_type, limit=limit, collection=collection
        )
    )


@tool()
@observed
async def get_document(doc_id: str, ctx: Context | None = None) -> dict:
    """Get document metadata, counts, and top-level TOC roots.

    Use this to verify an ingest: ``status`` (``ready`` / ``failed`` / …),
    ``parse_plan`` (how the file was parsed — text layer, OCR, Markdown
    direct), ``page_count`` / ``char_count``, and ``ingest_note`` (the
    入库备注 with its ``author``, so you can see who wrote it). ``toc_roots``
    lists top-level nodes; for the full tree use ``get_toc``.
    """
    return await _with_db(lambda db: _get_document(db, doc_id))


@tool()
@observed
async def get_toc(doc_id: str, depth: int = 2, ctx: Context | None = None) -> dict:
    """Get the TOC tree. depth=2 returns roots and their children.

    Returns ``{"doc_id", "title", "status", "parse_plan", "ingest_note_id",
    "depth", "collection", "roots"}``. Each root and child is a node:
    ``{"node_id", "id", "parent_id", "level", "heading_num", "title",
    "heading_path", "page_start", "page_end", "pdf_page_start",
    "pdf_page_end", "chunk_start", "chunk_end", "summary", "source",
    "confidence", "children"}``. Use ``node_id`` with read_section.

    Page fields come in two forms: ``page_start``/``page_end`` are 0-based
    internal indices; ``pdf_page_start``/``pdf_page_end`` are the 1-based
    PDF pages you cite. Always cite ``pdf_page_*``.
    """
    if not (doc_id or "").strip():
        raise ToolError("doc_id 不能为空")
    depth = max(1, min(int(depth or 1), 4))

    async def _run(db: AsyncSession) -> dict:
        try:
            return await _get_toc(db, doc_id, depth=depth)
        except ValueError as exc:
            raise _tool_error(exc) from exc

    return await _with_db(_run)


# ── ingest ────────────────────────────────────────────────────────────────
#
# Ingest is asynchronous on purpose: OCR on one image takes minutes and an
# MCP client will not hold a call open that long. ``ingest_path`` queues a
# job and returns immediately; poll ``get_ingest(job_id)`` for the terminal
# state. The job and its post-processing run in a detached child process, so
# the result survives this server exiting (a stdio client connects per call).


async def _ingest_engine_cached():
    settings = get_settings()
    cached = await _get_cached_engine(settings.incite_db_path)
    return cached.engine


def _ingest_actor(ctx: Context | None) -> str:
    """Who asked: the handshake name, unverified; never a tool argument."""
    return _client_name(ctx) or "mcp"


async def _create_ingest_job(
    *,
    path: str,
    collection_id: str,
    image_mode: str,
    doc_type: str,
    title: str,
    ingest_note: str,
    ctx: Context | None,
) -> dict:
    from .ingest import jobs as _jobs
    from .ingest.validate import validate_ingest_file

    settings = get_settings()
    extra_roots = list(getattr(settings, "incite_ingest_roots", []) or [])
    resolved = _jobs.resolve_ingest_path(
        path,
        data_dir=settings.incite_data_dir,
        extra_roots=extra_roots,
        db_path=settings.incite_db_path,
    )
    try:
        validate_ingest_file(resolved)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    engine = await _ingest_engine_cached()
    job = await _jobs.create_job(
        engine,
        file_path=resolved,
        collection_id=collection_id or None,
        image_mode=image_mode or "structured",
        ingest_note=ingest_note or "",
        actor=_ingest_actor(ctx),
        session_id=_log_session_id(ctx),
        source="mcp",
        doc_type=doc_type or None,
        title=title or None,
    )
    return job


@tool()
@observed
async def ingest_path(
    path: str,
    collection_id: str = "",
    image_mode: str = "structured",
    doc_type: str = "",
    title: str = "",
    ingest_note: str = "",
    wait_seconds: float = 0,
    ctx: Context | None = None,
) -> dict:
    """Ingest one local file into the library. Returns at once with a job.

    ``path`` must be inside the library data dir or a configured ingest root
    (``INCITE_INGEST_ROOTS``); a path outside them is refused. The file is
    read, never moved or deleted.

    Ingest is asynchronous — a screenshot runs OCR for minutes. The returned
    ``{"job": {...}}`` carries ``id`` and ``status``. Poll
    ``get_ingest(job_id)`` until ``status`` is ``ready``, ``failed`` or
    ``duplicate``. Pass ``wait_seconds`` (max 120) to block that long for a
    terminal state in this call.

    ``collection_id`` files the document into a topic; ``ingest_note`` is
    the 入库备注 and is recorded with *you* as its author. ``doc_type`` and
    ``title`` override the values inferred from the file. ``image_mode`` is
    ``structured`` (build a TOC) or ``text`` (one flat document), images
    only.
    """
    from .ingest import jobs as _jobs

    job = await _create_ingest_job(
        path=path,
        collection_id=collection_id,
        image_mode=image_mode,
        doc_type=doc_type,
        title=title,
        ingest_note=ingest_note,
        ctx=ctx,
    )
    engine = await _ingest_engine_cached()
    await _jobs.pump(engine)
    if wait_seconds and wait_seconds > 0:
        return {"job": await _wait_for_job(engine, job["id"], wait_seconds)}
    return {"job": await _jobs.get_job(engine, job["id"]) or job}


@tool()
@observed
async def ingest_paths(
    paths: list[str],
    collection_id: str = "",
    image_mode: str = "structured",
    doc_type: str = "",
    title: str = "",
    ingest_note: str = "",
    ctx: Context | None = None,
) -> dict:
    """Ingest several local files at once. Returns ``{"jobs": [...]}``.

    Each path is validated and queued independently: one bad path fails its
    own entry and does not block the rest. Concurrency is capped by
    ``INCITE_INGEST_CONCURRENCY``; extra jobs stay ``queued`` and start as
    earlier ones finish. Poll each job with ``get_ingest``.
    """
    from .ingest import jobs as _jobs

    paths = list(paths or [])
    if not paths:
        raise ToolError("paths 不能为空")
    if len(paths) > 50:
        raise ToolError("一次最多入库 50 个文件，请分批调用")

    created: list[dict] = []
    errors: list[dict] = []
    for raw in paths:
        try:
            job = await _create_ingest_job(
                path=raw,
                collection_id=collection_id,
                image_mode=image_mode,
                doc_type=doc_type,
                title=title,
                ingest_note=ingest_note,
                ctx=ctx,
            )
            created.append(job)
        except ToolError as exc:
            errors.append({"path": raw, "error": str(exc)})
    engine = await _ingest_engine_cached()
    await _jobs.pump(engine)
    jobs_out = []
    for job in created:
        jobs_out.append(await _jobs.get_job(engine, job["id"]) or job)
    return {"jobs": jobs_out, "errors": errors}


# Deliberately NOT decorated with ``@observed``: the wrapper's CallGuard
# caches successful dict results, so a repeated poll of the same job_id would
# return the stale ``queued`` payload and the poll would never advance.
@tool()
async def get_ingest(job_id: str, ctx: Context | None = None) -> dict:
    """Poll an ingest job by id. Returns ``{"job": {...}}``.

    ``status`` is one of ``queued`` (waiting for a slot), ``parsing`` /
    ``indexing`` (running), or the terminal ``ready`` / ``failed`` /
    ``duplicate``. While running, ``stage`` and ``progress`` say what is
    happening. On ``ready`` the payload carries ``doc_id`` (read it with
    ``get_document``) and ``similar_documents`` — near-duplicates already in
    the library, with ``duplicate_hint`` true for a strong match. On
    ``failed``, ``error`` is a readable reason. An unknown id returns
    ``{"job": None, "hint": ...}`` rather than raising.
    """
    from .ingest import jobs as _jobs

    if not (job_id or "").strip():
        raise ToolError("job_id 不能为空")
    engine = await _ingest_engine_cached()
    job = await _jobs.get_job(engine, job_id)
    if job is None:
        return {
            "job": None,
            "hint": "没有这个入库任务。任务 id 来自 ingest_path 的返回；"
            "服务重启后任务仍在库中，请核对 id。",
        }
    return {"job": job}


async def _wait_for_job(engine: Any, job_id: str, wait_seconds: float) -> dict:
    """Block up to ``wait_seconds`` for a terminal state, then return anyway."""
    import asyncio as _asyncio

    from .ingest import jobs as _jobs

    deadline = _asyncio.get_running_loop().time() + min(float(wait_seconds), 120.0)
    job = await _jobs.get_job(engine, job_id)
    while job is not None and job["status"] not in _jobs.TERMINAL_STATUSES:
        if _asyncio.get_running_loop().time() >= deadline:
            break
        await _asyncio.sleep(1.0)
        job = await _jobs.get_job(engine, job_id)
    return job or {}


@tool()
@observed
async def read_section(
    doc_id: str,
    node_id: str,
    max_chars: int = 8000,
    cursor: int = 0,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Read a whole section by node_id, with citation metadata.

    Pass actor_agent (your name) and task_id so the read is logged —
    the log answers "which agent used which material under which task".
    Long sections come back in pages: ``max_chars`` caps how much text one
    call returns (default 8000, clamped to 500–20000), and ``cursor`` says
    where to start (default 0). When the response's ``next_cursor`` is not
    null, there is more text — call again with ``cursor=next_cursor``.
    The response includes any confirmed errata for this section. Copy
    node_id from search/get_toc rather than building it from a section
    number; a guessed number is resolved to its parent section when no
    node exists (the response then carries ``resolved_from``).
    When ``citation_confidence`` is "low" (page-range fallback) the content
    may be incomplete: check it against the original page range before
    citing, and reread a neighbouring node if needed. Cite
    ``pdf_page_start`` / ``pdf_page_end`` (1-based PDF pages);
    ``printed_page_start`` / ``printed_page_end`` are null when no printed
    page label is stored.
    """
    if not (doc_id or "").strip() or not (node_id or "").strip():
        raise ToolError("doc_id 和 node_id 都不能为空")
    max_chars = max(500, min(int(max_chars or 8000), 20000))
    cursor = max(0, int(cursor or 0))
    async with _session() as db:
        try:
            result = await _read_section(
                db,
                doc_id,
                node_id=node_id,
                max_chars=max_chars,
                cursor=cursor,
                reader_agent=actor_agent or None,
                task_id=await _task_id_for(
                    db, ctx, task_id, f"读取 {doc_id} · {node_id}"
                ),
                session_id=_log_session_id(ctx),
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        errata = await _activity.errata_for_chunks(
            db, doc_id, result.get("chunk_ids", []), [result.get("node_id") or node_id]
        )
        chunks = result.get("chunks") or []
        if chunks:
            # Bind each figure to the chunk that covers it, so an external
            # agent sees the picture handle next to the text it recalls.
            for chunk in chunks:
                chunk["doc_id"] = doc_id
            try:
                await _resources.attach_resources(db, chunks)
            except Exception:
                pass  # resource refs are an aid, never a reason a read fails
            section_resources: list[dict] = []
            seen: set[tuple[str, str]] = set()
            for chunk in chunks:
                chunk["figures"] = _resources.figures_of(chunk)
                for ref in chunk.get("resources") or []:
                    key = (ref.get("type") or "", ref.get("resource_id") or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    section_resources.append(ref)
            result["resources"] = section_resources[:12]
        else:
            try:
                await _resources.attach_resources(db, [result])
            except Exception:
                pass
            result["figures"] = _resources.figures_of(result)
        await db.commit()
    if errata:
        result["errata"] = [
            _activity.erratum_out(erratum) for erratum in errata
        ]
    return result


@tool(profile=PROFILE_FULL)
@observed
async def list_resources(
    doc_id: str,
    page_start: int | None = None,
    page_end: int | None = None,
    type: str = "",
    query: str = "",
    limit: int = 50,
    ctx: Context | None = None,
) -> dict:
    """List a document's tables and figures as lightweight handles.

    Use this when you need a table or figure without running a text search:
    filter by ``type`` ("table" / "figure"), by 0-based page range, or by a
    caption substring in ``query`` (``"表1"`` / ``"图3"``). Each handle
    carries ``resource_id``, ``type``, ``title``, ``page``, ``node_id``,
    ``has_content`` and ``has_image``. Fetch the payload with
    read_resource(); resource ids are opaque handles, so never parse them.
    """

    async def _run(db: AsyncSession) -> dict:
        try:
            return await _resources.list_resources(
                db,
                doc_id,
                page_start=page_start,
                page_end=page_end,
                type_=type,
                query=query,
                limit=limit,
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc

    return await _with_db(_run)


@tool(profile=PROFILE_FULL)
@observed
async def read_resource(
    doc_id: str,
    resource_id: str,
    include_image: bool = False,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> list[dict | Image]:
    """Fetch one table or figure by resource_id.

    A table comes back as a rectangular Markdown grid (merged OCR cells are
    expanded). A figure returns its caption and metadata; pass
    ``include_image=True`` to also receive the image as MCP image content.
    Pass actor_agent (your name) and task_id to log the read. ``page`` is
    0-based and matches the page ranges in search/read_section citations.
    """
    async with _session() as db:
        try:
            payload, image_path = await _resources.get_resource(
                db, doc_id, resource_id
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        if actor_agent:
            try:
                await _activity.activity_write(
                    db,
                    "read",
                    actor_agent,
                    task_id=await _task_id_for(
                        db, ctx, task_id, f"读取资源 {doc_id} · {resource_id}"
                    ),
                    doc_id=doc_id,
                    node_id=payload.get("node_id"),
                    session_id=_log_session_id(ctx),
                )
            except ValueError:
                # A bad task_id must not stop the read itself.
                pass
        await db.commit()

    content: list[dict | Image] = [payload]
    if include_image:
        meta = {
            "mime": _resources.image_mime(image_path or ""),
            "bytes": 0,
            "url": f"/api/documents/{doc_id}/resources/{resource_id}/image",
        }
        payload["image_meta"] = meta
        if payload.get("type") != "figure":
            payload["image_include_error"] = "只有 figure 类型的资源可以取图"
        else:
            bridged = _bridge()
            root = (bridged.resources_root if bridged is not None else None) or (
                get_settings().resources_dir
            )
            safe = _resources.image_file(image_path, root)
            if safe is None:
                payload["image_include_error"] = "图片文件不可用或不在资源目录中"
            else:
                size = safe.stat().st_size
                meta["mime"] = _resources.image_mime(safe)
                meta["bytes"] = size
                if size > 4 * 1024 * 1024:
                    payload["image_include_error"] = "图片超过 4 MB，未发送给模型"
                else:
                    content.append(Image(path=safe))
    elif payload.get("type") == "figure":
        payload["hint"] = (
            "图不是引用证据；需要看图时调用 "
            f"read_resource(include_image=true) 读取 {resource_id}"
        )
    return content


@tool()
@observed
async def search(
    query: str,
    top_k: int = 8,
    collection: str = "",
    mode: str = "auto",
    filters: dict | None = None,
    doc_ids: list[str] | None = None,
    distinct_nodes: bool = True,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Section-first search with heading_path, page range, and chunk_ids.

    Returns ``{"results", "hint", "hints", "next", "empty_reason",
    "mode_requested", "mode_effective", "degraded", "mode_note", "filters",
    "channels_used", "scope"}``. Every hit carries its ``collection``
    ({"id","name"} or null when unfiled), the 0-based internal
    ``page_start/page_end``, and the agent-facing ``pdf_page_start`` /
    ``pdf_page_end`` (1-based PDF pages). Cite ``pdf_page_*``, not
    ``page_start``. ``printed_page_*`` are null until printed labels are
    stored. Results keep at most two hits per document and one hit per TOC
    node; pass ``distinct_nodes=false`` to see every matching chunk of a
    long section.

    ``mode`` is ``auto|lexical|semantic|hybrid``. Only lexical retrieval
    exists, so ``semantic`` / ``hybrid`` run lexical and say so with
    ``degraded=true`` and ``mode_note``.

    ``filters`` accepts document metadata only: ``doc_type``, ``source``,
    ``date_from``, ``date_to``, ``doc_ids``, ``doc_id`` (singular alias of
    ``doc_ids``). Unknown keys raise an error. ``doc_ids`` here narrows to
    those ids and intersects with ``filters``.

    Pass ``collection`` (id, exact name, or "unassigned") to narrow to one
    topic area; an unknown value falls back to a whole-library search and
    adds ``collection_note`` listing the valid collections. ``empty_reason``
    explains a zero-hit page (no_terms / collection_empty / filtered_out /
    scoped_miss / no_match); ``hints`` and ``next`` say what to try next.

    Every search is usage-logged (query, hits, ranks) for relevance
    feedback; call mark_used() on the chunk_ids you actually rely on.
    """
    query = (query or "").strip()
    if not query:
        raise ToolError("query 不能为空")
    top_k = max(1, min(int(top_k or 8), 12))
    mode_value = str(mode or "auto").strip().lower()
    if mode_value not in ("auto", "lexical", "semantic", "hybrid"):
        raise ToolError("mode 必须是 auto|lexical|semantic|hybrid")
    if filters is not None and not isinstance(filters, dict):
        raise ToolError("filters 必须是对象（dict）")
    async with _session() as db:
        try:
            try:
                payload = await scoped_search(
                    db,
                    query,
                    top_k=top_k,
                    collection=collection,
                    doc_ids=doc_ids,
                    filters=filters,
                    mode=mode_value,
                    distinct_nodes=distinct_nodes,
                )
            except _collections.CollectionNotFound as exc:
                # The model often derives a collection name from a document
                # title. A dead end costs a turn and teaches nothing; a
                # whole-library search still finds the document.
                payload = await scoped_search(
                    db,
                    query,
                    top_k=top_k,
                    collection="",
                    doc_ids=doc_ids,
                    filters=filters,
                    mode=mode_value,
                    distinct_nodes=distinct_nodes,
                )
                valid = "、".join(name for name, _count in exc.valid[:10]) or "（无）"
                payload["collection_note"] = (
                    f"未找到分区「{collection}」，已改为全库检索；可用分区：{valid}"
                )
        except ValueError as exc:
            # Unknown filter key / bad filter value / bad mode from the
            # core layer: surface the readable message as a tool error.
            raise ToolError(str(exc)) from exc
        hits = payload["results"]
        try:
            await _activity.usage_log_write(
                db, query, "search", hits,
                actor_agent=actor_agent or None,
                task_id=await _task_id_for(db, ctx, task_id, query),
            )
        except Exception:
            pass  # logging must never break retrieval
        await db.commit()
    if hits:
        try:
            async with _session() as db:
                per_hit = await _activity.errata_by_hit(db, hits)
            for hit, errata in zip(hits, per_hit):
                hit["errata"] = errata
        except Exception:
            pass
    if hits:
        try:
            async with _session() as db:
                await _resources.attach_resources(db, hits)
            for hit in hits:
                hit["figures"] = _resources.figures_of(hit)
        except Exception:
            pass
    return payload


@tool(profile=PROFILE_FULL)
@observed
async def ask(
    question: str,
    top_k: int = 3,
    max_chars: int = 1200,
    collection: str = "",
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Extractive answer with section citations.

    Every citation carries the 0-based internal ``page_start/page_end`` and
    the 1-based ``pdf_page_start/pdf_page_end``; cite ``pdf_page_*`` (the
    same field search and read_section expose), not ``page_start``.

    ``collection`` narrows retrieval to one topic area (id, exact name, or
    "unassigned"). Citations carry their ``collection``; a zero-hit scoped
    answer explains which collections do have hits. Retrieval is
    usage-logged like search; the answer carries confirmed errata for the
    cited sections under "errata".
    """
    # Clamp like search: an unclamped/negative top_k or max_chars would let a
    # caller pull far more than intended (top_k=-1, max_chars=-1, huge values).
    top_k = max(1, min(int(top_k or 3), 12))
    max_chars = max(200, min(int(max_chars or 1200), 20000))
    collection = str(collection or "")
    async with _session() as db:
        try:
            result = await ask_question(
                db, question, top_k=top_k, max_chars=max_chars, collection=collection
            )
        except _collections.CollectionNotFound as exc:
            raise _tool_error(exc) from exc
        hits = result.get("hits", [])
        try:
            await _activity.usage_log_write(
                db, question, "ask", hits,
                actor_agent=actor_agent or None,
                task_id=await _task_id_for(db, ctx, task_id, question),
            )
        except Exception:
            pass
        try:
            errata = await _activity.confirmed_errata_hint(db, hits)
        except Exception:
            errata = []
        await db.commit()
    if errata:
        result["errata"] = errata
    anchors = [*result.get("citations", []), *result.get("hits", [])]
    if anchors:
        try:
            async with _session() as db:
                await _resources.attach_resources(db, anchors)
            for anchor in anchors:
                anchor["figures"] = _resources.figures_of(anchor)
        except Exception:
            pass
    return result


@tool()
@observed
async def mark_used(
    chunk_id: int,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Flag a retrieved chunk as actually used in your answer/work.
    usage_log rows start used=0; marking them builds the signal for
    which InCiteSource content genuinely helps (future relevance weighting).
    """
    from sqlalchemy import update

    async with _session() as db:
        values = {"used": 1, "actor_agent": actor_agent or None}
        # Do not clear a task_id the search already stamped: only overwrite
        # it when this caller names one (or the session supplies its task).
        effective_task = await _task_id_for(db, ctx, task_id, "标记使用")
        if effective_task:
            values["task_id"] = effective_task
        stmt = (
            update(_activity.UsageLog)
            .where(
                _activity.UsageLog.chunk_id == chunk_id,
                _activity.UsageLog.used == 0,
            )
            .values(**values)
        )
        result = await db.execute(stmt)
        await db.commit()
        return {"marked": result.rowcount}


# ── console runs for external agents ──────────────────────────────────
# The console watches a connection through these two tools plus the
# automatic observation in `observed`. run_start names the work; run_end
# closes it with a real answer. Neither is required: the first retrieval
# call on a connection opens a run on its own, so an agent that has not
# adopted them still shows up.


@tool(profile=PROFILE_FULL)
async def run_start(
    question: str,
    actor_agent: str = "",
    prior_run_id: str = "",
    allow_notes: bool = True,
    max_calls: int = 8,
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Open a task for this connection and name the work.

    Call this when you start a task: every following search / read / note is
    filed under it, and the task appears on the InCiteSource 任务 page (not the
    test bench). Pass task_id to attach the run to a task you created with
    task_create(); omit it and a new "外部会话" task is opened with this
    question as its title. One connection owns at most one running run;
    starting another closes the previous one and its task. Keep the returned
    run id and pass it to run_end: a client that opens a fresh connection
    per call cannot otherwise be matched to the run it started. Other calls
    are still attributed by the server-assigned session.
    """
    client = _client_name(ctx) or actor_agent or None
    async with _session() as db:
        if task_id and await db.get(Task, task_id) is None:
            raise _tool_error(ValueError(f"task not found: {task_id}"))
        run = await _external.start_run(
            db,
            session_id=_session_id(ctx),
            client=client,
            question=question,
            allow_notes=allow_notes,
            max_calls=max_calls,
            prior_run_id=prior_run_id or None,
            task_id=task_id or None,
        )
        await db.commit()
        return {
            "run_id": run.id,
            "task_id": run.task_id,
            "question": run.question,
            "status": run.status,
            "session_id": run.session_id,
            "client": run.client,
        }


@tool(profile=PROFILE_FULL)
async def run_end(
    status: str = "done",
    answer: str = "",
    error: str = "",
    run_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Close a console run.

    Call it when the task is finished so the console stops showing the run
    as live and records the final answer. status is "done" (default) or
    "failed"; on failure pass error. Pass the ``run_id`` returned by
    run_start: clients that open a new connection per call (DSH, Claude
    Code) cannot be identified by the connection at run_end time. Without
    run_id the tool falls back to this connection's running run. Calling it
    twice is harmless; the second call returns the already-closed run.
    The answer is recorded as text — the console cannot verify quotes from
    an external agent, so citations are left empty rather than fabricated.
    """
    if status not in ("done", "failed"):
        raise _tool_error(ValueError("status must be 'done' or 'failed'"))
    async with _session() as db:
        run = await _external.finish_run(
            db,
            session_id=_session_id(ctx),
            status=status,
            answer=answer or None,
            error=error or None,
            run_id=run_id.strip() or None,
        )
        await db.commit()
        if run is None:
            return {"error": "这个连接没有进行中的 run"}
        return {
            "run_id": run.id,
            "task_id": run.task_id,
            "status": run.status,
            "answer": run.answer,
            "error": run.error,
        }


# ── lessons learned + task outcome scores ─────────────────────────────


@tool(profile=PROFILE_FULL)
async def lesson_write(
    trigger: str,
    issue: str,
    solution: str,
    actor_agent: str,
    keywords: str = "",
    task_id: str = "",
    doc_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Record a structured lesson learned so other agents don't repeat it.
    trigger: when does this apply (task/document type/section type);
    issue: what went wrong; solution: what to do instead. Write lessons
    only when a task failed or needed rework — keep the store clean."""
    async with _session() as db:
        lesson = await _activity.lesson_write(
            db, trigger, issue, solution,
            author_agent=actor_agent,
            keywords=keywords or None,
            task_id=await _task_id_for(db, ctx, task_id, trigger),
            doc_id=doc_id or None,
            author_session=_log_session_id(ctx),
        )
        await db.commit()
        return _activity.lesson_out(lesson)


@tool(profile=PROFILE_FULL)
async def lesson_search(query: str, top_k: int = 5) -> list[dict]:
    """Search lessons by trigger/keywords/issue. Call this when starting a
    task: lessons whose trigger matches your scenario are returned first."""
    async with _session() as db:
        lessons = await _activity.lesson_search(db, query, top_k=top_k)
        await db.commit()
        return [_activity.lesson_out(lesson) for lesson in lessons]


@tool(profile=PROFILE_FULL)
async def score_write(
    task_id: str,
    dimension: str,
    value: str,
    actor_agent: str,
    comment: str = "",
) -> dict:
    """Score a finished task's outcome. dimension: e.g. hit_rate,
    correctness, rework, completeness; value: number or short verdict;
    comment: why. Scores are separate from the activity log and feed
    future relevance weighting."""
    async with _session() as db:
        score = await _activity.score_write(
            db, task_id, dimension, value,
            by=actor_agent,
            comment=comment or None,
        )
        await db.commit()
        return _activity.score_out(score)


@tool(profile=PROFILE_FULL)
async def score_list(task_id: str = "", dimension: str = "", limit: int = 50) -> list[dict]:
    """List task outcome scores, newest first, optionally filtered."""
    async with _session() as db:
        scores = await _activity.score_list(
            db, task_id=task_id or None, dimension=dimension or None, limit=limit
        )
        return [_activity.score_out(score) for score in scores]


@tool()
@observed
async def add_note(
    body: str,
    kind: str = "note",
    author: str = "",
    doc_id: str = "",
    node_id: str = "",
    chunk_id: int | None = None,
    task_id: str = "",
    reply_to: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Leave a hand-off note for other agents.

    kind: "note" (what was done), "pitfall" (what went wrong),
    "handoff" (state for the next agent). "ingest" is rejected: 入库备注
    is written by the human at upload time and is read-only for agents.
    Anchor it to a document
    (and optionally node/chunk) or leave doc_id empty for the common area.
    A node_id or chunk_id that does not belong to doc_id is refused, so a
    note is never stored on an anchor that reads back as nothing.
    reply_to links this note to the note id it responds to.
    Prefix the body with @author of the note you answer.

    Pass task_id to attach the note to the task you are working on. The task
    page then shows this note together with the reads, cites and errata from
    the same task, which is what makes the hand-off readable later.

    author is who you want to be known as (e.g. "claude-code", "codex").
    It is self-declared and unverified; omit it and the MCP client's own
    name is used. The server also stamps a session id, so notes from one
    connection can be grouped even when two agents share a name.
    """
    if not author.strip():
        author = _client_name(ctx) or "anonymous"
    body = (body or "").strip()
    if not body:
        raise ToolError("body 不能为空")
    if kind == "ingest":
        raise ToolError(
            "入库备注由人类在上传时填写，agent 只能读取，不能创建或修改"
        )
    async with _session() as db:
        if doc_id and await db.get(Document, doc_id) is None:
            raise ToolError(f"文档不存在：{doc_id}")
        if node_id and doc_id:
            # A note anchored to a node that does not exist reads back as
            # "lost": the writer thinks it succeeded, the reader never sees
            # it. Refuse the anchor instead of storing a dangling pointer.
            exists = (
                await db.execute(
                    select(1).where(
                        TocNode.doc_id == doc_id, TocNode.node_id == node_id
                    )
                )
            ).first()
            if exists is None:
                raise ToolError(f"节点不存在：{node_id}（doc {doc_id}）")
        if chunk_id is not None:
            if not doc_id:
                raise ToolError("给了 chunk_id 就必须同时给 doc_id")
            exists = (
                await db.execute(
                    select(1).where(Chunk.id == chunk_id, Chunk.doc_id == doc_id)
                )
            ).first()
            if exists is None:
                raise ToolError(f"切片不存在：chunk {chunk_id}（doc {doc_id}）")
        if not task_id and reply_to is not None:
            # A reply belongs to the same work unit as the note it answers;
            # inheriting task_id keeps the thread on the task timeline
            # instead of dropping it back into the unattached common pool.
            parent = await db.get(AgentNote, reply_to)
            if parent is not None and parent.task_id:
                task_id = parent.task_id
        if not task_id:
            task_id = await _task_id_for(
                db, ctx, task_id, body.splitlines()[0][:200]
            ) or ""
        if task_id and await db.get(Task, task_id) is None:
            raise ToolError(f"task not found: {task_id}")
        row = AgentNote(
            author=author,
            kind=kind if kind in ("note", "pitfall", "handoff") else "note",
            body=body,
            doc_id=doc_id or None,
            node_id=node_id or None,
            chunk_id=chunk_id,
            task_id=task_id or None,
            session_id=_log_session_id(ctx),
            reply_to=reply_to,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {
            "id": row.id,
            "author": row.author,
            "kind": row.kind,
            "body": row.body,
            "doc_id": row.doc_id,
            "node_id": row.node_id,
            "chunk_id": row.chunk_id,
            "task_id": row.task_id,
            "reply_to": row.reply_to,
            "session_id": row.session_id,
            "created_at": row.created_at,
        }


@tool(profile=PROFILE_FULL)
async def list_notes(
    doc_id: str = "",
    task_id: str = "",
    author: str = "",
    kind: str = "",
    include_retracted: bool = False,
    limit: int = 50,
) -> list[dict]:
    """Read hand-off notes, newest first. Check notes before redoing work
    another agent may have already done.

    kind="ingest" returns 入库备注 — a human's note written when the file
    was uploaded, explaining what it is and why it is in the library. It is
    read-only for agents; it is not a hand-off and cannot be edited.

    Pass ``task_id`` to read exactly the notes handed over for one task —
    the same task whose reads, cites and errata ``activity_list`` shows.

    A note corrected with note_update shows its current body and
    ``current_rev`` (e.g. 2); ``get_note_history`` returns the earlier
    versions. Retracted notes are hidden unless ``include_retracted=true``.
    """
    async with _session() as db:
        rows = await _activity.notes_list(
            db,
            doc_id=doc_id or None,
            task_id=task_id or None,
            author=author or None,
            kind=kind or None,
            limit=limit,
            include_retracted=include_retracted,
        )
        return [_activity.note_out(row) for row in rows]


@tool(profile=PROFILE_FULL)
async def task_timeline(task_id: str, limit: int = 200) -> dict:
    """One task's merged timeline: activities *and* hand-off notes.

    ``activity_list`` only reads the append-only ``activities`` table, so a
    hand-off written with ``add_note(kind='handoff', task_id=...)`` was
    invisible there. This tool merges both sources (the same view the Web
    task page shows). Use it before starting work on a task.
    """
    async with _session() as db:
        result = await _activity.task_timeline(db, task_id, limit=limit)
    if result is None:
        raise ToolError(f"task not found: {task_id}")
    return result


@tool(profile=PROFILE_FULL)
async def delete_note(
    note_id: int, author: str, ctx: Context | None = None
) -> dict:
    """Delete your own note.

    Ownership is proven by the server-assigned session that wrote the note,
    not by the self-reported ``author`` name (which any client can claim).
    The ``author`` argument is kept for backwards compatibility and is only
    consulted for legacy notes that predate session stamping.

    入库备注 (kind="ingest") is human-owned and cannot be deleted by agents.
    """
    from sqlalchemy import delete

    async with _session() as db:
        row = await db.get(AgentNote, note_id)
        if row is None:
            return {"deleted": 0}
        if row.kind == "ingest":
            raise ToolError("入库备注由人类维护，agent 不能删除")
        caller_session = _log_session_id(ctx)
        if row.session_id:
            # Note carries a server-assigned session: only that session owns it.
            if caller_session is None or caller_session != row.session_id:
                raise ToolError("只能删除本连接（同一 session）写入的备注")
        elif row.author != author:
            # Legacy note without a session: fall back to the old name check.
            raise ToolError("只能删除自己写的备注（author 不匹配）")
        result = await db.execute(
            delete(AgentNote).where(AgentNote.id == note_id)
        )
        await db.commit()
        return {"deleted": result.rowcount}


@tool()
@observed
async def note_update(
    note_id: int,
    body: str,
    reason: str = "",
    author: str = "",
    ctx: Context | None = None,
) -> dict:
    """Correct a hand-off note by appending a revision.

    The old body is kept in the revision chain — this is an erratum-style
    correction, not an overwrite. ``reason`` says why (e.g. "措辞校准").
    Any agent may correct a note: attribution and reason are recorded, and
    nothing is lost, so the one-call-one-connection identity problem does
    not make corrections impossible. 入库备注 is human-owned and refused.
    Read the chain with get_note_history(note_id).
    """
    text = (body or "").strip()
    if not text:
        raise ToolError("body 不能为空")
    who = author.strip() or _client_name(ctx) or "anonymous"
    async with _session() as db:
        try:
            row = await _activity.note_update(
                db, note_id, text, author=who, reason=reason or None
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        await db.commit()
        await db.refresh(row)
        return _activity.note_out(row)


@tool(profile=PROFILE_FULL)
@observed
async def note_retract(
    note_id: int,
    reason: str = "",
    author: str = "",
    ctx: Context | None = None,
) -> dict:
    """Retract a note (hidden from the default list, history kept).

    Use it when the note is wrong as a whole rather than needing a
    correction — note_update is the better tool for a fixable mistake.
    Nothing is deleted: list_notes(include_retracted=true) and
    get_note_history still show it. 入库备注 is human-owned and refused.
    """
    who = author.strip() or _client_name(ctx) or "anonymous"
    async with _session() as db:
        try:
            row = await _activity.note_retract(
                db, note_id, author=who, reason=reason or None
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        await db.commit()
        await db.refresh(row)
        return _activity.note_out(row)


@tool(profile=PROFILE_FULL)
async def get_note_history(note_id: int) -> dict:
    """Every version of a note: rev 1 (original) through the current one.

    Each revision carries body, author, reason and created_at. Use it when
    a note says it was corrected and you need to know what changed.
    """
    async with _session() as db:
        result = await _activity.note_history(db, note_id)
    if result is None:
        raise ToolError(f"note not found: {note_id}")
    return result


# ── activity layer: tasks + append-only activity log ──────────────────


@tool(profile=PROFILE_FULL)
async def task_create(
    title: str,
    goal: str = "",
    owner_agent: str = "",
    task_id: str = "",
) -> dict:
    """Create a task agents cooperate on. Reads, cites, notes, handoffs
    and errata can attach to it, so the next agent sees what material the
    task used and what came of it. Pass task_id to use your own ID."""
    async with _session() as db:
        task = await _activity.task_create(
            db,
            title,
            goal=goal or None,
            owner_agent=owner_agent or None,
            task_id=task_id or None,
        )
        await db.commit()
        return _activity.task_out(task)


@tool(profile=PROFILE_FULL)
async def task_update(
    task_id: str,
    status: str = "",
    owner_agent: str = "",
    goal: str = "",
) -> dict:
    """Update a task's status (open/doing/blocked/done/archived), owner or goal."""
    async with _session() as db:
        task = await _activity.task_update(
            db,
            task_id,
            status=status or None,
            owner_agent=owner_agent or None,
            goal=goal or None,
        )
        if task is None:
            raise ValueError(f"task not found: {task_id}")
        await db.commit()
        return _activity.task_out(task)


@tool(profile=PROFILE_FULL)
async def task_list(status: str = "", owner_agent: str = "", limit: int = 20) -> list[dict]:
    """List tasks, newest activity first, optionally filtered."""
    async with _session() as db:
        tasks = await _activity.task_list(
            db, status=status, owner_agent=owner_agent, limit=limit
        )
        return [_activity.task_out(task) for task in tasks]


@tool()
async def activity_write(
    kind: str,
    actor_agent: str,
    content: str = "",
    task_id: str = "",
    doc_id: str = "",
    node_id: str = "",
    chunk_id: int | None = None,
    session_id: str = "",
    reply_to: int | None = None,
    accepts: bool | None = None,
    scope: str = "error",
    supersedes_doc_id: str = "",
    supersedes_node_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Append an activity to the shared log. kind:
    - "cite": you used a section in your answer (anchor doc/node);
    - "note": remark on the material;
    - "handoff": state for the next agent on a task;
    - "erratum": this InCiteSource content is WRONG — anchor it, describe the
      error and the correct reading. Creates an erratum (status proposed).
      scope: "error" (mistake in text), "superseded" (legal: replaced or
      repealed by another document/clause — pass supersedes_doc_id or say
      where the replacement lives), "retracted" (academic: withdrawn,
      must not be cited without its retraction notice);
    - "review": verdict on an erratum (reply_to its activity id).
      accepts=true confirms the erratum (it will then be returned
      alongside the content in retrieval); accepts=false rejects it.
      Verify the original content yourself before accepting. You cannot
      confirm your own erratum — the reviewer must differ from the
      proposer.
    Reads are auto-logged by read_section; do not write them manually.

    session_id is accepted for backwards compatibility and ignored: the
    server always stamps the connection's own session, which a client
    cannot choose."""
    async with _session() as db:
        activity = await _activity.activity_write(
            db,
            kind,
            actor_agent,
            content=content or None,
            task_id=await _task_id_for(
                db, ctx, task_id, (content or "").splitlines()[0][:200] if content else ""
            ),
            doc_id=doc_id or None,
            node_id=node_id or None,
            chunk_id=chunk_id,
            # Never trust the caller's session_id: it is an identity claim and
            # would let one agent forge another connection's rows. Stamp the
            # server-assigned id for this MCP connection instead (S4).
            session_id=_log_session_id(ctx),
            reply_to=reply_to,
            scope=scope,
            supersedes_doc_id=supersedes_doc_id or None,
            supersedes_node_id=supersedes_node_id or None,
        )
        erratum_result = None
        if kind == "review" and accepts is not None and reply_to is not None:
            try:
                # Two-party gate keyed on the server-assigned session, not the
                # self-reported name: an agent cannot confirm its own erratum
                # by simply declaring a different actor_agent (S4).
                erratum = await _activity.confirm_erratum(
                    db, reply_to, actor_agent, accepts,
                    reviewer_session=_log_session_id(ctx),
                )
            except ValueError as exc:
                await db.rollback()
                raise ValueError(str(exc)) from exc
            if erratum is not None:
                erratum_result = _activity.erratum_out(erratum)
        await db.commit()
        out = _activity.activity_out(activity)
        if erratum_result is not None:
            out["erratum"] = erratum_result
        return out


@tool(profile=PROFILE_FULL)
async def activity_list(
    task_id: str = "",
    doc_id: str = "",
    node_id: str = "",
    actor_agent: str = "",
    kind: str = "",
    reply_to: int | None = None,
    since: str = "",
    limit: int = 20,
) -> list[dict]:
    """List activities, newest first. Filter by task / doc / node / agent /
    kind / reply_to / since (ISO datetime). This reads the append-only
    ``activities`` log only; hand-off notes written with add_note live in a
    separate table. Use task_timeline(task_id=...) to see both together."""
    async with _session() as db:
        activities = await _activity.activity_list(
            db,
            task_id=task_id or None,
            doc_id=doc_id or None,
            node_id=node_id or None,
            actor_agent=actor_agent or None,
            kind=kind or None,
            reply_to=reply_to,
            since=since or None,
            limit=limit,
        )
        return [_activity.activity_out(a) for a in activities]


# ── curator tool surface (ADR-0002 §5) ──
#
# These wrap ``app.curation.dispatch`` — the same implementation the curator's
# in-process loop calls. Acceptance: a propose_ops call through MCP and
# through dispatch returns byte-identical results.


async def _curation_call(doc_id: str, name: str, args: dict | None = None) -> dict:
    from .curation.dispatch import Dispatcher

    settings = get_settings()
    async with _session() as db:
        dispatcher = Dispatcher(db, settings.incite_data_dir, doc_id)
        try:
            result = await dispatcher.dispatch(name, args or {})
        except Exception as exc:  # DispatchError and tool-level errors
            raise ToolError(str(exc)) from exc
        await db.commit()
    return result


@tool(profile=PROFILE_FULL)
async def get_pages_overview(doc_id: str, start: int = 0, limit: int = 60) -> dict:
    """Survey pages cheaply: per-page block count, label mix, chars,
    whether the page is a printed TOC page, and figure count."""
    return await _curation_call(doc_id, "get_pages_overview", {"start": start, "limit": limit})


@tool(profile=PROFILE_FULL)
async def get_page_blocks(doc_id: str, pages: list[int]) -> dict:
    """Typed OCR blocks for specific pages. ``label`` is the OCR label
    verbatim; ``bbox`` is not a font-size proxy."""
    return await _curation_call(doc_id, "get_page_blocks", {"pages": pages})


@tool(profile=PROFILE_FULL)
async def get_page_text(doc_id: str, pages: list[int]) -> dict:
    """Plain text of specific pages, cheaper than the block stream."""
    return await _curation_call(doc_id, "get_page_text", {"pages": pages})


@tool(profile=PROFILE_FULL)
async def get_chunks(doc_id: str, node_id: str = "", limit: int = 100, offset: int = 0) -> dict:
    """Slice list: index, node, pages, char count, 80-char preview."""
    # Clamp: limit=-1 would return every slice, and a huge limit would too;
    # offset<0 is meaningless. Keep a sane window like the other list tools.
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    return await _curation_call(
        doc_id, "get_chunks", {"node_id": node_id, "limit": limit, "offset": offset}
    )


@tool(profile=PROFILE_FULL)
@observed
async def find_similar(doc_id: str, ctx: Context | None = None) -> dict:
    """Find near-duplicates of a document already in the library.

    Returns ``{"doc_id", "similar": [...], "duplicate_hint"}``. A match is
    either the same document designation (a strong match) or a close SimHash
    (the same content with different bytes — e.g. a re-taken screenshot).
    Use it before ingesting a file you suspect is already present.
    """
    from sqlalchemy import select

    from .index import similarity as _similarity
    from .models import Document

    async def _run(db: AsyncSession) -> dict:
        doc = await db.get(Document, doc_id)
        if doc is None:
            raise ToolError(f"文档不存在：{doc_id}")
        await _similarity.ensure_fingerprint(db, doc)
        candidates = (
            (
                await db.execute(
                    select(Document)
                    .where(
                        Document.namespace_id == doc.namespace_id,
                        Document.id != doc.id,
                        Document.status == "ready",
                    )
                    .order_by(Document.updated_at.desc())
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        for row in candidates:
            if not row.simhash:
                try:
                    await _similarity.ensure_fingerprint(db, row)
                except Exception:
                    pass
        similar = _similarity.similar_to(
            title=doc.title,
            body=await _similarity.body_head(db, doc.id),
            simhash=doc.simhash,
            candidates=[
                {"doc_id": row.id, "title": row.title, "simhash": row.simhash}
                for row in candidates
            ],
        )
        return {
            "doc_id": doc.id,
            "similar": similar,
            "duplicate_hint": any(item["strong"] for item in similar),
        }

    return await _with_db(_run)


@tool(profile=PROFILE_FULL)
async def get_quality(doc_id: str = "") -> dict:
    """Quality issues (the same enumeration the quality page shows)."""
    return await _curation_call(doc_id or "", "get_quality", {})


@tool(profile=PROFILE_FULL)
async def list_quality_signals(days: int = 7, limit: int = 20) -> dict:
    """Library-wide read-only patrol signals.

    Quality issues grouped by kind, zero-hit queries, documents searched but
    never marked used, proposals waiting for a human, recent automatic
    rollbacks and errata counts. Use it to find what deserves attention; it
    changes nothing.
    """
    return await _curation_call(
        "", "list_quality_signals", {"days": days, "limit": limit}
    )


@tool(profile=PROFILE_FULL)
async def get_search_signals(doc_id: str, days: int = 7) -> dict:
    """Zero-hit queries that may be about this document, with current keywords
    and the shared terms. A lead for ``set_keywords``, not a verdict."""
    return await _curation_call(
        doc_id, "get_search_signals", {"days": days}
    )


@tool(profile=PROFILE_FULL)
async def get_usage(doc_id: str) -> dict:
    """Usage aggregates: queries that surfaced this document, mark_used rate."""
    return await _curation_call(doc_id, "get_usage", {})


@tool(profile=PROFILE_FULL)
async def get_toc_nodes(doc_id: str) -> dict:
    """Flat TOC node list: id, parent, level, number, title, pages, source."""
    return await _curation_call(doc_id, "get_toc_nodes", {})


@tool(profile=PROFILE_FULL)
async def get_printed_toc_llm(doc_id: str, use_cache: bool = True) -> dict:
    """An LLM reading of the printed TOC, to compare against the stored one.

    Returns entries with printed page, resolved page index and level. Use it
    when the stored TOC looks wrong and you want a second opinion on what the
    document's own contents page says. Requires a configured LLM endpoint;
    without one it reports available=false rather than failing.
    """
    return await _curation_call(doc_id, "get_printed_toc_llm", {"use_cache": use_cache})


@tool(profile=PROFILE_FULL)
async def request_toc_rebuild(
    doc_id: str, reason: str, node_id: str = ""
) -> dict:
    """File a 纲目复审 work order when the TOC structure itself is wrong.

    Writes a task (kind ``gangmu-review``) plus a hand-off note; changes no
    content. 纲目 re-derives the subtree and files a proposal for human
    approval. Use this instead of patching a structural error with set_page.
    """
    return await _curation_call(
        doc_id,
        "request_toc_rebuild",
        {"node_id": node_id, "reason": reason},
    )


@tool()
async def propose_ops(doc_id: str, ops: list[dict], rationale: str = "") -> dict:
    """Submit a fix program. Each op is validated; the response says
    accepted / pending_human / dropped, with a reason for every drop."""
    return await _curation_call(doc_id, "propose_ops", {"ops": ops, "rationale": rationale})


@tool(profile=PROFILE_FULL)
async def get_proposal(doc_id: str, proposal_id: str) -> dict:
    """Read a proposal's verdict and per-op outcomes."""
    return await _curation_call(doc_id, "get_proposal", {"proposal_id": proposal_id})


class _SessionCtx:
    """Shared engine across tool calls (unlike _with_db, keeps one engine)."""

    def __init__(self) -> None:
        self._engine = None

    async def __aenter__(self):
        bridged = _bridge()
        if bridged is not None:
            # The console owns this session; do not close or commit it here.
            self._engine = None
            self._session = bridged.session
            return self._session
        settings = get_settings()
        # Reuse the process-level engine instead of building and disposing a
        # pool (plus re-running ensure_schema) on every tool call.
        self._cached = await _get_cached_engine(settings.incite_db_path)
        self._engine = self._cached.engine
        self._session = session_factory(self._engine)()
        return self._session

    async def __aexit__(self, *exc):
        if getattr(self, "_engine", None) is None:
            return
        # Close the session but keep the shared engine alive for the next call.
        await self._session.close()


def _session() -> _SessionCtx:
    return _SessionCtx()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="incite-mcp")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args(argv)

    active = build_server(_active_profile())
    if args.transport != "stdio":
        enforce_bind_host(args.host)
        active.run(
            "streamable-http", host=args.host, port=args.port
        )
    else:
        active.run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())