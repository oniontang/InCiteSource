from __future__ import annotations

import asyncio
import json
import time

import sqlalchemy
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.agent.models import AgentRun, AgentStep
from app.agent.runner import execute_run as agent_execute_run
from app.agent.runner import run_out as agent_run_out
from app.agent.runner import step_out as agent_step_out
from app.models import utcnow_iso
from app.api.dependencies import app_engine, app_session
from app.api.schemas import RunIn


router = APIRouter()


# ── agent console: runs ─────────────────────────────────────────────
# One question = one run. The loop runs as a detached task (LLM calls are
# in a worker thread; the event loop stays responsive) and persists every
# step, so GET /api/runs/{id} is a complete replay and the SSE endpoint is
# only a live view over the same rows.


@router.post("/api/runs")
async def api_start_run(request: Request, body: RunIn) -> dict:
    async with app_session(request) as session:
        # The console answers from the 编修 agent's bound endpoint by
        # default: same model the curation loop uses, one place to
        # configure. Falls back to the shared default endpoint.
        from app.llm.purpose import resolve_runtime

        resolved, endpoint_name, _cfg = await resolve_runtime(session, "bianxiu")
        if resolved is None:
            raise HTTPException(
                status_code=409,
                detail="尚未配置模型端点。请先在「设置 → 模型端点」添加并启用一个端点。",
            )
        if body.priorRunId and await session.get(AgentRun, body.priorRunId) is None:
            raise HTTPException(status_code=404, detail="prior run not found")
        run = AgentRun(
            question=body.question,
            allow_notes=body.allowNotes,
            max_calls=body.maxCalls,
            max_tokens=body.maxTokens,
            prior_run_id=body.priorRunId,
            endpoint=endpoint_name,
            model=resolved.incite_llm_model,
        )
        session.add(run)
        await session.commit()
        await session.refresh(run)
    task = asyncio.create_task(
        agent_execute_run(run.id, engine=app_engine(request.app), settings=resolved)
    )
    request.app.state.run_tasks.add(task)
    task.add_done_callback(request.app.state.run_tasks.discard)
    return {"run": agent_run_out(run, [])}


@router.get("/api/runs")
async def api_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    source: str | None = Query(default=None),
    include_abandoned: bool = Query(default=False),
) -> dict:
    """Run history, newest first.

    ``source=console`` is what the test bench asks for: external MCP
    sessions are work, archived as tasks on the 任务 page. Their runs
    stay fetchable by id (the task page links to the trace) but are not
    mixed into the test bench history.

    Runs whose client vanished are marked ``abandoned`` by the TTL sweep;
    they are history, not live work, so the default listing leaves them
    out. ``include_abandoned=true`` shows the full archive.
    """
    async with app_session(request) as session:
        stmt = sqlalchemy.select(AgentRun).order_by(AgentRun.created_at.desc())
        if source:
            stmt = stmt.where(AgentRun.source == source)
        if not include_abandoned:
            stmt = stmt.where(AgentRun.status != "abandoned")
        rows = (await session.execute(stmt.limit(limit))).scalars().all()
    return {"runs": [agent_run_out(row, []) for row in rows]}


@router.get("/api/runs/{run_id}")
async def api_run_detail(request: Request, run_id: str) -> dict:
    async with app_session(request) as session:
        run = await session.get(AgentRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        steps = (
            (
                await session.execute(
                    sqlalchemy.select(AgentStep)
                    .where(AgentStep.run_id == run_id)
                    .order_by(AgentStep.seq)
                )
            )
            .scalars()
            .all()
        )
    return {"run": agent_run_out(run, steps)}


@router.post("/api/runs/{run_id}/cancel")
async def api_cancel_run(request: Request, run_id: str) -> dict:
    async with app_session(request) as session:
        run = await session.get(AgentRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        if run.status not in ("queued", "running"):
            raise HTTPException(status_code=409, detail="run 已结束，不能取消")
        run.status = "cancelled"
        run.error = "用户取消"
        run.finished_at = utcnow_iso()
        await session.commit()
        await session.refresh(run)
    return {"run": agent_run_out(run, [])}


@router.get("/api/runs/{run_id}/events")
async def api_run_events(request: Request, run_id: str) -> StreamingResponse:
    async with app_session(request) as session:
        if await session.get(AgentRun, run_id) is None:
            raise HTTPException(status_code=404, detail="run not found")

    async def stream():
        last = 0
        deadline = time.monotonic() + 600
        while True:
            async with app_session(request) as session:
                run = await session.get(AgentRun, run_id)
                if run is None:
                    yield 'event: error\ndata: {"error":"run not found"}\n\n'
                    return
                status = run.status
                steps = (
                    (
                        await session.execute(
                            sqlalchemy.select(AgentStep)
                            .where(
                                AgentStep.run_id == run_id,
                                AgentStep.seq > last,
                            )
                            .order_by(AgentStep.seq)
                        )
                    )
                    .scalars()
                    .all()
                )
            for step in steps:
                last = step.seq
                yield (
                    "data: "
                    + json.dumps(agent_step_out(step), ensure_ascii=False)
                    + "\n\n"
                )
            if status in {"done", "failed"}:
                yield "event: done\ndata: {}\n\n"
                return
            if time.monotonic() > deadline:
                yield 'event: timeout\ndata: {}\n\n'
                return
            await asyncio.sleep(0.3)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
