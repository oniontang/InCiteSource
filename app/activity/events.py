"""Append and read task events, including correction proposals."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Task, Activity
from .errata import erratum_upsert


ACTIVITY_KINDS = (
    "read",      # read_section auto-logged
    "cite",      # agent used a section in its answer
    "note",      # free-form remark anchored to material
    "handoff",   # state handed to the next agent
    "erratum",   # "this InCiteSource content is wrong" — QA signal
    "review",    # verdict on errata / content quality
)


async def activity_write(
    db: AsyncSession,
    kind: str,
    actor_agent: str,
    content: str | None = None,
    task_id: str | None = None,
    doc_id: str | None = None,
    node_id: str | None = None,
    chunk_id: int | None = None,
    session_id: str | None = None,
    reply_to: int | None = None,
    scope: str = "error",
    supersedes_doc_id: str | None = None,
    supersedes_node_id: str | None = None,
) -> Activity:
    if kind not in ACTIVITY_KINDS:
        raise ValueError(f"invalid kind: {kind}")
    if not actor_agent:
        raise ValueError("actor_agent is required")
    if kind in ("note", "handoff", "erratum", "review") and not (content or "").strip():
        raise ValueError(f"kind={kind} requires content")
    if kind == "erratum" and doc_id is None and node_id is None:
        raise ValueError("erratum must anchor to a document or node")
    if kind == "review" and reply_to is None:
        raise ValueError("review must reply_to an erratum id")

    if task_id is not None and await db.get(Task, task_id) is None:
        raise ValueError(f"task not found: {task_id}")

    activity = Activity(
        kind=kind,
        task_id=task_id,
        doc_id=doc_id,
        node_id=node_id,
        chunk_id=chunk_id,
        actor_agent=actor_agent,
        session_id=session_id,
        content=content,
        reply_to=reply_to,
    )
    db.add(activity)
    await db.flush()

    if kind == "erratum" and doc_id:
        await erratum_upsert(
            db,
            doc_id,
            node_id,
            content or "",
            proposed_by=actor_agent,
            chunk_id=chunk_id,
            activity_id=activity.id,
            scope=scope,
            supersedes_doc_id=supersedes_doc_id,
            supersedes_node_id=supersedes_node_id,
        )
    return activity


async def activity_list(
    db: AsyncSession,
    task_id: str | None = None,
    doc_id: str | None = None,
    node_id: str | None = None,
    actor_agent: str | None = None,
    kind: str | None = None,
    reply_to: int | None = None,
    since: str | None = None,
    limit: int = 20,
) -> list[Activity]:
    stmt = select(Activity).order_by(Activity.id.desc())
    if task_id:
        stmt = stmt.where(Activity.task_id == task_id)
    if doc_id:
        stmt = stmt.where(Activity.doc_id == doc_id)
    if node_id:
        stmt = stmt.where(Activity.node_id == node_id)
    if actor_agent:
        stmt = stmt.where(Activity.actor_agent == actor_agent)
    if kind:
        stmt = stmt.where(Activity.kind == kind)
    if reply_to is not None:
        stmt = stmt.where(Activity.reply_to == reply_to)
    if since:
        stmt = stmt.where(Activity.created_at >= since)
    stmt = stmt.limit(max(1, min(limit, 200)))
    return list((await db.execute(stmt)).scalars().all())


def activity_out(activity: Activity) -> dict:
    return {
        "id": activity.id,
        "kind": activity.kind,
        "task_id": activity.task_id,
        "doc_id": activity.doc_id,
        "node_id": activity.node_id,
        "chunk_id": activity.chunk_id,
        "actor_agent": activity.actor_agent,
        "session_id": activity.session_id,
        "content": activity.content,
        "reply_to": activity.reply_to,
        "created_at": activity.created_at,
    }
