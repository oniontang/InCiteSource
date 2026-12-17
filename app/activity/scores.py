"""Write and list task evaluation scores."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Task, Score


async def score_write(
    db: AsyncSession,
    task_id: str,
    dimension: str,
    value: str,
    by: str,
    comment: str | None = None,
) -> Score:
    if await db.get(Task, task_id) is None:
        raise ValueError(f"task not found: {task_id}")
    if not dimension.strip() or not value.strip() or not by:
        raise ValueError("dimension, value and by are required")
    score = Score(
        task_id=task_id,
        dimension=dimension.strip()[:40],
        value=value.strip()[:200],
        by=by,
        comment=comment,
    )
    db.add(score)
    await db.flush()
    return score


async def score_list(
    db: AsyncSession,
    task_id: str | None = None,
    dimension: str | None = None,
    limit: int = 50,
) -> list[Score]:
    stmt = select(Score).order_by(Score.id.desc())
    if task_id:
        stmt = stmt.where(Score.task_id == task_id)
    if dimension:
        stmt = stmt.where(Score.dimension == dimension)
    stmt = stmt.limit(max(1, min(limit, 200)))
    return list((await db.execute(stmt)).scalars().all())


def score_out(score: Score) -> dict:
    return {
        "id": score.id,
        "task_id": score.task_id,
        "dimension": score.dimension,
        "value": score.value,
        "by": score.by,
        "comment": score.comment,
        "created_at": score.created_at,
    }
