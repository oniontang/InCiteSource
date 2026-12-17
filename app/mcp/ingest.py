"""MCP ingest tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.mcp import runtime
from app.mcp.observation import observed
from app.mcp.runtime import _log_session_id


# ── ingest ────────────────────────────────────────────────────────────────
#
# Ingest is asynchronous on purpose: OCR on one image takes minutes and an
# MCP client will not hold a call open that long. ``ingest_path`` queues a
# job and returns immediately; poll ``get_ingest(job_id)`` for the terminal
# state. The job and its post-processing run in a detached child process, so
# the result survives this server exiting (a stdio client connects per call).


def _ingest_actor(ctx: Context | None) -> str:
    """Who asked: the handshake name, unverified; never a tool argument."""
    return runtime._client_name(ctx) or "mcp"


async def _create_ingest_job(
    *,
    settings: Settings,
    engine: AsyncEngine,
    path: str,
    collection_id: str,
    image_mode: str,
    doc_type: str,
    title: str,
    ingest_note: str,
    ctx: Context | None,
) -> dict:
    from app.ingest import jobs as _jobs
    from app.services.ingest import enqueue_file

    extra_roots = list(getattr(settings, "incite_ingest_roots", []) or [])
    try:
        resolved = _jobs.resolve_ingest_path(
            path,
            data_dir=settings.incite_data_dir,
            extra_roots=extra_roots,
            db_path=settings.incite_db_path,
        )
        return await enqueue_file(
            engine, resolved, source="mcp", actor=_ingest_actor(ctx),
            session_id=_log_session_id(ctx), collection_id=collection_id,
            image_mode=image_mode, ingest_note=ingest_note,
            doc_type=doc_type, title=title,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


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
    from app.ingest import jobs as _jobs

    settings = runtime.get_settings()
    async with runtime.engine_for(settings.incite_db_path) as engine:
        job = await _create_ingest_job(
            settings=settings, engine=engine,
            path=path,
            collection_id=collection_id,
            image_mode=image_mode,
            doc_type=doc_type,
            title=title,
            ingest_note=ingest_note,
            ctx=ctx,
        )
        await _jobs.pump(engine)
        if wait_seconds and wait_seconds > 0:
            return {"job": await _wait_for_job(engine, job["id"], wait_seconds)}
        return {"job": await _jobs.get_job(engine, job["id"]) or job}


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
    from app.ingest import jobs as _jobs

    paths = list(paths or [])
    if not paths:
        raise ToolError("paths 不能为空")
    if len(paths) > 50:
        raise ToolError("一次最多入库 50 个文件，请分批调用")

    settings = runtime.get_settings()
    async with runtime.engine_for(settings.incite_db_path) as engine:
        created: list[dict] = []
        errors: list[dict] = []
        for raw in paths:
            try:
                job = await _create_ingest_job(
                    settings=settings, engine=engine,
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
        await _jobs.pump(engine)
        jobs_out = []
        for job in created:
            jobs_out.append(await _jobs.get_job(engine, job["id"]) or job)
        return {"jobs": jobs_out, "errors": errors}


# Deliberately NOT decorated with ``@observed``: the wrapper's CallGuard
# caches successful dict results, so a repeated poll of the same job_id would
# return the stale ``queued`` payload and the poll would never advance.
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
    from app.ingest import jobs as _jobs

    if not (job_id or "").strip():
        raise ToolError("job_id 不能为空")
    settings = runtime.get_settings()
    async with runtime.engine_for(settings.incite_db_path) as engine:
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

    from app.ingest import jobs as _jobs

    deadline = _asyncio.get_running_loop().time() + min(float(wait_seconds), 120.0)
    job = await _jobs.get_job(engine, job_id)
    while job is not None and job["status"] not in _jobs.TERMINAL_STATUSES:
        if _asyncio.get_running_loop().time() >= deadline:
            break
        await _asyncio.sleep(1.0)
        job = await _jobs.get_job(engine, job_id)
    return job or {}
