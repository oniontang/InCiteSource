"""MCP activity tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context

from app.activity import errata as _errata
from app.activity import events as _events
from app.activity import tasks as _tasks
from app.mcp.runtime import _log_session_id, _task_id_for, _session


# ── activity layer: tasks + append-only activity log ──────────────────


async def task_create(
    title: str,
    goal: str = "",
    owner_agent: str = "",
    task_id: str = "",
) -> dict:
    """Create a task agents cooperate on. Reads, cites, notes, handoffs
    and errata can attach to it, so the next agent sees what material the
    task used and what came of it. Pass task_id to use your own ID."""
    async with _session() as db:
        task = await _tasks.task_create(
            db,
            title,
            goal=goal or None,
            owner_agent=owner_agent or None,
            task_id=task_id or None,
        )
        await db.commit()
        return _tasks.task_out(task)


async def task_update(
    task_id: str,
    status: str = "",
    owner_agent: str = "",
    goal: str = "",
) -> dict:
    """Update a task's status (open/doing/blocked/done/archived), owner or goal."""
    async with _session() as db:
        task = await _tasks.task_update(
            db,
            task_id,
            status=status or None,
            owner_agent=owner_agent or None,
            goal=goal or None,
        )
        if task is None:
            raise ValueError(f"task not found: {task_id}")
        await db.commit()
        return _tasks.task_out(task)


async def task_list(status: str = "", owner_agent: str = "", limit: int = 20) -> list[dict]:
    """List tasks, newest activity first, optionally filtered."""
    async with _session() as db:
        tasks = await _tasks.task_list(
            db, status=status, owner_agent=owner_agent, limit=limit
        )
        return [_tasks.task_out(task) for task in tasks]


async def activity_write(
    kind: str,
    actor_agent: str,
    content: str = "",
    task_id: str = "",
    doc_id: str = "",
    node_id: str = "",
    chunk_id: int | None = None,
    session_id: str = "",
    reply_to: int | None = None,
    accepts: bool | None = None,
    scope: str = "error",
    supersedes_doc_id: str = "",
    supersedes_node_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Append an activity to the shared log. kind:
    - "cite": you used a section in your answer (anchor doc/node);
    - "note": remark on the material;
    - "handoff": state for the next agent on a task;
    - "erratum": this InCiteSource content is WRONG — anchor it, describe the
      error and the correct reading. Creates an erratum (status proposed).
      scope: "error" (mistake in text), "superseded" (legal: replaced or
      repealed by another document/clause — pass supersedes_doc_id or say
      where the replacement lives), "retracted" (academic: withdrawn,
      must not be cited without its retraction notice);
    - "review": verdict on an erratum (reply_to its activity id).
      accepts=true confirms the erratum (it will then be returned
      alongside the content in retrieval); accepts=false rejects it.
      Verify the original content yourself before accepting. You cannot
      confirm your own erratum — the reviewer must differ from the
      proposer.
    Reads are auto-logged by read_section; do not write them manually.

    session_id is accepted for backwards compatibility and ignored: the
    server always stamps the connection's own session, which a client
    cannot choose."""
    async with _session() as db:
        activity = await _events.activity_write(
            db,
            kind,
            actor_agent,
            content=content or None,
            task_id=await _task_id_for(
                db, ctx, task_id, (content or "").splitlines()[0][:200] if content else ""
            ),
            doc_id=doc_id or None,
            node_id=node_id or None,
            chunk_id=chunk_id,
            # Never trust the caller's session_id: it is an identity claim and
            # would let one agent forge another connection's rows. Stamp the
            # server-assigned id for this MCP connection instead (S4).
            session_id=_log_session_id(ctx),
            reply_to=reply_to,
            scope=scope,
            supersedes_doc_id=supersedes_doc_id or None,
            supersedes_node_id=supersedes_node_id or None,
        )
        erratum_result = None
        if kind == "review" and accepts is not None and reply_to is not None:
            try:
                # Two-party gate keyed on the server-assigned session, not the
                # self-reported name: an agent cannot confirm its own erratum
                # by simply declaring a different actor_agent (S4).
                erratum = await _errata.confirm_erratum(
                    db, activity.id, actor_agent, accepts,
                    reviewer_session=_log_session_id(ctx),
                )
            except ValueError as exc:
                await db.rollback()
                raise ValueError(str(exc)) from exc
            if erratum is not None:
                erratum_result = _errata.erratum_out(erratum)
        await db.commit()
        out = _events.activity_out(activity)
        if erratum_result is not None:
            out["erratum"] = erratum_result
        return out


async def activity_list(
    task_id: str = "",
    doc_id: str = "",
    node_id: str = "",
    actor_agent: str = "",
    kind: str = "",
    reply_to: int | None = None,
    since: str = "",
    limit: int = 20,
) -> list[dict]:
    """List activities, newest first. Filter by task / doc / node / agent /
    kind / reply_to / since (ISO datetime). This reads the append-only
    ``activities`` log only; hand-off notes written with add_note live in a
    separate table. Use task_timeline(task_id=...) to see both together."""
    async with _session() as db:
        activities = await _events.activity_list(
            db,
            task_id=task_id or None,
            doc_id=doc_id or None,
            node_id=node_id or None,
            actor_agent=actor_agent or None,
            kind=kind or None,
            reply_to=reply_to,
            since=since or None,
            limit=limit,
        )
        return [_events.activity_out(a) for a in activities]
