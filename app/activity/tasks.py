"""Create, update and query work units."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import utcnow_iso
from .models import Task


TASK_STATUSES = ("open", "doing", "blocked", "done", "archived")


async def task_create(
    db: AsyncSession,
    title: str,
    goal: str | None = None,
    owner_agent: str | None = None,
    task_id: str | None = None,
    kind: str = "task",
) -> Task:
    from ..models import new_uuid

    task = Task(
        id=task_id or new_uuid(),
        title=title,
        goal=goal,
        owner_agent=owner_agent,
        kind=kind,
    )
    db.add(task)
    await db.flush()
    return task


async def task_get(db: AsyncSession, task_id: str) -> Task | None:
    return await db.get(Task, task_id)


def recent_tasks():
    return select(Task).order_by(Task.updated_at.desc())


async def task_list(
    db: AsyncSession,
    status: str = "",
    owner_agent: str = "",
    limit: int = 20,
) -> list[Task]:
    stmt = recent_tasks()
    if status:
        stmt = stmt.where(Task.status == status)
    if owner_agent:
        stmt = stmt.where(Task.owner_agent == owner_agent)
    stmt = stmt.limit(max(1, min(limit, 100)))
    return list((await db.execute(stmt)).scalars().all())


async def task_update(
    db: AsyncSession,
    task_id: str,
    status: str | None = None,
    owner_agent: str | None = None,
    goal: str | None = None,
) -> Task | None:
    task = await db.get(Task, task_id)
    if task is None:
        return None
    if status is not None:
        if status not in TASK_STATUSES:
            raise ValueError(f"invalid status: {status}")
        task.status = status
    if owner_agent is not None:
        task.owner_agent = owner_agent
    if goal is not None:
        task.goal = goal
    task.updated_at = utcnow_iso()
    await db.flush()
    return task


def task_out(task: Task) -> dict:
    return {
        "id": task.id,
        "title": task.title,
        "goal": task.goal,
        "kind": task.kind,
        "status": task.status,
        "owner_agent": task.owner_agent,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }
