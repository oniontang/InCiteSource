from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.dependencies import app_session
from app.activity.tasks import recent_tasks
from app.activity.timeline import task_timeline


router = APIRouter()


@router.get("/api/tasks")
async def api_tasks(request: Request, limit: int = Query(default=50, le=200)) -> dict:
    """Activity-layer tasks (cross-agent, cross-session work units).

    Deliberately separate from /api/jobs: jobs are ingest queue rows
    derived from document status, tasks are the units agents cooperate
    on. Conflating them made the overview's "recent tasks" panel empty
    whenever every document was ready.
    """
    async with app_session(request) as session:
        rows = (await session.scalars(recent_tasks().limit(max(1, min(limit, 200))))).all()
    tasks = [
        {
            "id": row.id,
            "title": row.title,
            "goal": row.goal,
            # "session" = an external MCP agent's automatically grouped
            # work; the page labels it differently from agent-created tasks.
            "kind": row.kind or "task",
            "status": row.status,
            "owner": row.owner_agent,
            "createdAt": row.created_at,
            "updatedAt": row.updated_at,
        }
        for row in rows
    ]
    open_count = sum(1 for task in tasks if task["status"] in ("open", "doing", "blocked"))
    return {
        "tasks": tasks,
        "counts": {
            "open": open_count,
            "done": sum(1 for task in tasks if task["status"] == "done"),
            "archived": sum(1 for task in tasks if task["status"] == "archived"),
        },
    }


@router.get("/api/tasks/{task_id}")
async def api_task_detail(request: Request, task_id: str) -> dict:
    """One task with its whole timeline.

    The task's value is not its title — it is the reads, cites, errata,
    reviews and hand-offs attached to it. Those live in two tables:
    ``activities`` (everything written through activity_write, including
    the auto-logged reads) and ``agent_notes`` (notes carrying task_id).
    ``index.activity.task_timeline`` is the one merge point; MCP uses it
    too, so the two surfaces cannot drift.
    """
    async with app_session(request) as session:
        payload = await task_timeline(session, task_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="task not found")
    return payload
