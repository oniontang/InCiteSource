from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from app.db import session_factory
from app.api.dependencies import app_engine


logger = logging.getLogger(__name__)


async def _ensure_schema(app: FastAPI) -> None:
    """Create any tables/columns the running database is missing."""
    from app.db import ensure_schema

    await ensure_schema(app_engine(app))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bring an existing database up to date before the first request.

    Lifespan rather than the deprecated ``on_event("startup")``: Starlette
    dropped on_startup in 1.0 and FastAPI only keeps it alive through a
    compatibility shim, so a future release may remove it — and a lifecycle
    that registers ``lifespan=`` would silently skip an ``on_event`` hook.
    """
    try:
        async with _running_library(app):
            yield
    finally:
        engine = app.state.search_engine
        if engine is not None:
            await engine.dispose()
            app.state.search_engine = None


@asynccontextmanager
async def _running_library(app: FastAPI) -> AsyncIterator[None]:
    await _ensure_schema(app)
    # Legacy external MCP runs predate activity-layer tasks; file them once
    # so the 任务 page is not empty for work already done.
    from app.agent.external import backfill_external_tasks

    try:
        await backfill_external_tasks(app_engine(app))
    except Exception:
        pass  # a migration must never keep the console from starting
    # External runs whose client vanished are ghost "进行中" rows; the
    # console shows history, not ghosts. Status-only: rows are kept.
    from app.agent.external import prune_stale_runs

    try:
        async with session_factory(app_engine(app))() as session:
            await prune_stale_runs(session)
            await session.commit()
    except Exception:
        pass
    from app.ingest.bench import fail_stale_processing_scenarios

    await fail_stale_processing_scenarios(session_factory(app_engine(app)))

    # Ingest jobs left active by a previous process: adopt finished ones,
    # fail dead ones, leave queued ones for the pump. This is what makes a
    # GET by upload id answer a terminal state after a restart.
    from app.ingest import jobs as jobs_mod

    try:
        await jobs_mod.reconcile_jobs(
            app_engine(app),
            db_path=app.state.db_path,
            data_dir=Path(app.state.data_dir),
        )
    except Exception:
        logger.exception("ingest job reconciliation failed")

    # A background pump keeps a queue that outlived its uploader moving even
    # if nobody is polling. Cheap: it only claims when capacity is free.
    pump_stop = asyncio.Event()

    async def _pump_loop() -> None:
        while not pump_stop.is_set():
            try:
                await jobs_mod.pump(
                    app_engine(app),
                    db_path=app.state.db_path,
                    data_dir=Path(app.state.data_dir),
                )
            except Exception:
                logger.exception("ingest pump failed")
            try:
                await asyncio.wait_for(pump_stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                continue

    pump_task = asyncio.create_task(_pump_loop())
    app.state.ingest_pump_task = pump_task
    try:
        yield
    finally:
        pump_stop.set()
        # Let queue launchers finish recording child PIDs before disposing
        # the engine. Parsing itself runs in detached child processes.
        runs = tuple(app.state.run_tasks)
        for task in runs:
            task.cancel()
        await asyncio.gather(
            pump_task, *app.state.upload_tasks, *runs, return_exceptions=True
        )
