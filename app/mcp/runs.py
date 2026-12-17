"""MCP runs tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context

from app.agent import external as _external
from app.activity.models import Task
from app.mcp import runtime
from app.mcp.runtime import _session, _tool_error


# ── console runs for external agents ──────────────────────────────────
# The console watches a connection through these two tools plus the
# automatic observation in `observed`. run_start names the work; run_end
# closes it with a real answer. Neither is required: the first retrieval
# call on a connection opens a run on its own, so an agent that has not
# adopted them still shows up.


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
    client = runtime._client_name(ctx) or actor_agent or None
    async with _session() as db:
        if task_id and await db.get(Task, task_id) is None:
            raise _tool_error(ValueError(f"task not found: {task_id}"))
        run = await _external.start_run(
            db,
            session_id=runtime._session_id(ctx),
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
            session_id=runtime._session_id(ctx),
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
