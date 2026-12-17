"""MCP entry point. External profiles and the console share one ordered registry."""

from __future__ import annotations

import argparse
import logging
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app import __version__
from app.agent.instructions import instructions_for
from app.bindguard import enforce_bind_host
from app.mcp import runtime
from app.mcp.observation import observed
from app.mcp.runtime import Bridge, bridge, dispose_cached_engines, _session_id
from app.mcp.library import (
    library_overview,
    overview,
    list_collections,
    list_documents,
    get_document,
    get_toc,
)
from app.mcp.ingest import ingest_path, ingest_paths, get_ingest
from app.mcp.reading import read_section, list_resources, read_resource
from app.mcp.retrieval import search, ask, mark_used
from app.mcp.runs import run_start, run_end
from app.mcp.feedback import lesson_write, lesson_search, score_write, score_list
from app.mcp.notes import (
    add_note,
    list_notes,
    task_timeline,
    delete_note,
    note_update,
    note_retract,
    get_note_history,
)
from app.mcp.activity import (
    task_create,
    task_update,
    task_list,
    activity_write,
    activity_list,
)
from app.mcp.curation import (
    get_pages_overview,
    get_page_blocks,
    get_page_text,
    get_chunks,
    find_similar,
    get_quality,
    list_quality_signals,
    get_search_signals,
    get_usage,
    get_toc_nodes,
    get_printed_toc_llm,
    request_toc_rebuild,
    propose_ops,
    get_proposal,
)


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

SERVER_DESCRIPTION = (
    "InCiteSource: a local-first AI memory over your documents, with TOC "
    "sections, cited search, extractive answers, and agent hand-off notes."
)


@asynccontextmanager
async def _ingest_lifespan(server: "MCPServer"):
    """Recover interrupted jobs and release only this server's pools on exit."""
    from app.ingest import jobs as _jobs

    async with runtime.engine_scope() as cache:
        settings = runtime.get_settings()
        engine = await cache.get(settings.incite_db_path)
        try:
            await _jobs.reconcile_jobs(
                engine,
                db_path=settings.incite_db_path,
                data_dir=settings.incite_data_dir,
            )
        except Exception:
            logger.exception("ingest job reconciliation failed")
        yield


def _active_profile() -> str:
    """Profile selected by ``INCITE_TOOLS``; unknown values mean default."""
    global _INVALID_PROFILE_WARNED
    value = (runtime.get_settings().incite_tools or PROFILE_DEFAULT).strip().lower()
    if value not in _PROFILES:
        if not _INVALID_PROFILE_WARNED:
            _INVALID_PROFILE_WARNED = True
            logger.warning("未知 INCITE_TOOLS 值 %r，已回落到 default", value)
        return PROFILE_DEFAULT
    return value


# Registration is explicit and ordered. Importing a tool module never
# mutates a running server. New tools are full-only unless opted in above.
_HANDLERS = (
    library_overview,
    overview,
    list_collections,
    list_documents,
    get_document,
    get_toc,
    ingest_path,
    ingest_paths,
    get_ingest,
    read_section,
    list_resources,
    read_resource,
    search,
    ask,
    mark_used,
    run_start,
    run_end,
    lesson_write,
    lesson_search,
    score_write,
    score_list,
    add_note,
    list_notes,
    task_timeline,
    delete_note,
    note_update,
    note_retract,
    get_note_history,
    task_create,
    task_update,
    task_list,
    activity_write,
    activity_list,
    get_pages_overview,
    get_page_blocks,
    get_page_text,
    get_chunks,
    find_similar,
    get_quality,
    list_quality_signals,
    get_search_signals,
    get_usage,
    get_toc_nodes,
    get_printed_toc_llm,
    request_toc_rebuild,
    propose_ops,
    get_proposal,
)
_REGISTRY = [
    (fn.__name__, fn, PROFILE_DEFAULT if fn.__name__ in DEFAULT_TOOLS else PROFILE_FULL)
    for fn in _HANDLERS
]
_names = {name for name, _, _ in _REGISTRY}
if len(_names) != len(_HANDLERS) or not DEFAULT_TOOLS <= _names:
    raise RuntimeError("Duplicate MCP tool name or missing default tool")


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


# The console always has the complete tool surface, independent of INCITE_TOOLS.
server = build_server(PROFILE_FULL)


def tool(*, name: str | None = None, profile: str = PROFILE_DEFAULT):
    """Register an extension for the console and subsequently built servers."""
    if profile not in _PROFILES:
        raise ValueError(f"Unknown tool profile: {profile}")

    def register(fn):
        tool_name = name or fn.__name__
        if any(existing == tool_name for existing, _, _ in _REGISTRY):
            raise ValueError(f"Duplicate tool: {tool_name}")
        server.tool(tool_name)(fn)
        _REGISTRY.append((tool_name, fn, profile))
        return fn

    return register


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
