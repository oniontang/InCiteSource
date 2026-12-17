"""MCP feedback tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context

from app.activity import lessons as _lessons
from app.activity import scores as _scores
from app.mcp.runtime import _log_session_id, _task_id_for, _session


# ── lessons learned + task outcome scores ─────────────────────────────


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
        lesson = await _lessons.lesson_write(
            db, trigger, issue, solution,
            author_agent=actor_agent,
            keywords=keywords or None,
            task_id=await _task_id_for(db, ctx, task_id, trigger),
            doc_id=doc_id or None,
            author_session=_log_session_id(ctx),
        )
        await db.commit()
        return _lessons.lesson_out(lesson)


async def lesson_search(query: str, top_k: int = 5) -> list[dict]:
    """Search lessons by trigger/keywords/issue. Call this when starting a
    task: lessons whose trigger matches your scenario are returned first."""
    async with _session() as db:
        lessons = await _lessons.lesson_search(db, query, top_k=top_k)
        await db.commit()
        return [_lessons.lesson_out(lesson) for lesson in lessons]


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
        score = await _scores.score_write(
            db, task_id, dimension, value,
            by=actor_agent,
            comment=comment or None,
        )
        await db.commit()
        return _scores.score_out(score)


async def score_list(task_id: str = "", dimension: str = "", limit: int = 50) -> list[dict]:
    """List task outcome scores, newest first, optionally filtered."""
    async with _session() as db:
        scores = await _scores.score_list(
            db, task_id=task_id or None, dimension=dimension or None, limit=limit
        )
        return [_scores.score_out(score) for score in scores]
