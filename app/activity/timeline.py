"""Merge events, notes and external agent runs for a single task."""

from __future__ import annotations

from sqlalchemy import and_, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ..agent.models import AgentRun
from ..models import AgentNote, Document, TocNode
from .models import Task, Activity


def _entries(model, source, actor, content, task_id):
    return select(
        literal(source).label("source"), model.id, model.kind,
        actor.label("actor"), content.label("content"),
        model.doc_id.label("docId"), model.node_id.label("nodeId"),
        model.chunk_id.label("chunkId"), model.reply_to.label("replyTo"),
        model.created_at.label("createdAt"),
    ).where(model.task_id == task_id)


def _timeline_query(task_id: str, limit: int):
    # Limit the merged stream before joining titles. Ties use the same
    # (timestamp, source, id) ordering in both the cut and the display.
    stream = union_all(
        _entries(Activity, "activity", Activity.actor_agent, Activity.content, task_id),
        _entries(AgentNote, "note", AgentNote.author, AgentNote.body, task_id),
    ).subquery()
    latest = select(stream).order_by(
        stream.c.createdAt.desc(), stream.c.source.desc(), stream.c.id.desc()
    )
    if limit:
        latest = latest.limit(max(1, min(limit, 1000)))
    page = latest.subquery()
    return (
        select(
            page, Document.title.label("docTitle"),
            TocNode.title.label("nodeTitle"), TocNode.heading_path.label("headingPath"),
        )
        .outerjoin(Document, Document.id == page.c.docId)
        .outerjoin(TocNode, and_(
            TocNode.doc_id == page.c.docId, TocNode.node_id == page.c.nodeId
        ))
        .order_by(page.c.createdAt, page.c.source, page.c.id)
    )


async def task_timeline(
    db: AsyncSession, task_id: str, limit: int = 200
) -> dict | None:
    """One task's whole timeline: append-only activities plus hand-off notes.

    Notes written through ``add_note`` live in ``agent_notes`` while reads,
    cites, errata and ``activity_write`` hand-offs live in ``activities``.
    The Web task page already merged them; the MCP surface did not, so an
    agent following the server instructions ("activity_list(task_id=...) to
    see what previous agents handed over") could never see a hand-off note.
    This is the single merge point both surfaces now use.
    """
    task = await db.get(Task, task_id)
    if task is None:
        return None

    entries = await db.execute(_timeline_query(task_id, limit))
    timeline = [dict(row) for row in entries.mappings()]
    # Counts refer to the full task, even if only the last page was requested.
    activity_count, note_count = (await db.execute(select(
        select(func.count()).where(Activity.task_id == task_id).scalar_subquery(),
        select(func.count()).where(AgentNote.task_id == task_id).scalar_subquery(),
    ))).one()
    runs = (await db.execute(
        select(AgentRun.id, AgentRun.question, AgentRun.status, AgentRun.client,
               AgentRun.created_at, AgentRun.finished_at)
        .where(AgentRun.task_id == task_id)
        .order_by(AgentRun.created_at)
    )).all()

    return {
        "task": {
            "id": task.id,
            "title": task.title,
            "goal": task.goal,
            "kind": task.kind,
            "status": task.status,
            "owner": task.owner_agent,
            "createdAt": task.created_at,
            "updatedAt": task.updated_at,
        },
        "runs": [
            {
                "id": run.id,
                "question": run.question,
                "status": run.status,
                "client": run.client,
                "createdAt": run.created_at,
                "finishedAt": run.finished_at,
            }
            for run in runs
        ],
        "timeline": timeline,
        "counts": {
            "activities": activity_count,
            "notes": note_count,
            "runs": len(runs),
            "total": activity_count + note_count,
        },
    }
