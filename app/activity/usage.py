"""Log ranked retrieval hits and zero-result queries."""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import UsageLog, Task


async def usage_log_write(
    db: AsyncSession,
    query: str,
    tool: str,
    hits: list[dict],
    actor_agent: str | None = None,
    task_id: str | None = None,
) -> int:
    """Persist one usage row per retrieved hit (rank preserved).

    A query with no hits writes a single ``rank=0`` row with no document, so a
    miss is recorded instead of vanishing. That row is the raw material for the
    search-quality loop (``docs/self-evolution.md`` §5.4.2): it says what people
    asked for and the library could not answer. Hit rows keep ``rank >= 1``,
    so ``rank = 0`` identifies a miss without a schema change; retrieval heat
    ignores NULL-document rows.
    """
    from ..models import new_uuid

    if task_id is not None and await db.get(Task, task_id) is None:
        task_id = None  # never let logging break retrieval
    if not hits:
        db.add(
            UsageLog(
                query=query[:1000],
                tool=tool,
                doc_id=None,
                node_id=None,
                chunk_id=None,
                rank=0,
                used=0,
                actor_agent=actor_agent,
                task_id=task_id,
            )
        )
        await db.flush()
        return 0
    for rank, hit in enumerate(hits, start=1):
        db.add(
            UsageLog(
                query=query[:1000],
                tool=tool,
                doc_id=hit.get("doc_id"),
                node_id=hit.get("node_id"),
                chunk_id=hit.get("chunk_id"),
                rank=rank,
                used=0,
                actor_agent=actor_agent,
                task_id=task_id,
            )
        )
    await db.flush()
    return len(hits)


async def mark_used(
    db: AsyncSession, chunk_id: int, actor_agent: str, task_id: str | None
) -> int:
    """Keep the search task association when no replacement is supplied."""
    values = {"used": 1, "actor_agent": actor_agent or None}
    if task_id:
        values["task_id"] = task_id
    result = await db.execute(
        update(UsageLog)
        .where(UsageLog.chunk_id == chunk_id, UsageLog.used == 0)
        .values(**values)
    )
    return result.rowcount
