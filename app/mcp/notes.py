"""MCP notes tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select

from app.activity import notes as _notes
from app.activity import timeline as _timeline
from app.activity.models import Task
from app.models import AgentNote, Chunk, Document, TocNode
from app.mcp import runtime
from app.mcp.runtime import _log_session_id, _task_id_for, _session, _tool_error
from app.mcp.observation import observed


@observed
async def add_note(
    body: str,
    kind: str = "note",
    author: str = "",
    doc_id: str = "",
    node_id: str = "",
    chunk_id: int | None = None,
    task_id: str = "",
    reply_to: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Leave a hand-off note for other agents.

    kind: "note" (what was done), "pitfall" (what went wrong),
    "handoff" (state for the next agent). "ingest" is rejected: 入库备注
    is written by the human at upload time and is read-only for agents.
    Anchor it to a document
    (and optionally node/chunk) or leave doc_id empty for the common area.
    A node_id or chunk_id that does not belong to doc_id is refused, so a
    note is never stored on an anchor that reads back as nothing.
    reply_to links this note to the note id it responds to.
    Prefix the body with @author of the note you answer.

    Pass task_id to attach the note to the task you are working on. The task
    page then shows this note together with the reads, cites and errata from
    the same task, which is what makes the hand-off readable later.

    author is who you want to be known as (e.g. "claude-code", "codex").
    It is self-declared and unverified; omit it and the MCP client's own
    name is used. The server also stamps a session id, so notes from one
    connection can be grouped even when two agents share a name.
    """
    if not author.strip():
        author = runtime._client_name(ctx) or "anonymous"
    body = (body or "").strip()
    if not body:
        raise ToolError("body 不能为空")
    if kind == "ingest":
        raise ToolError(
            "入库备注由人类在上传时填写，agent 只能读取，不能创建或修改"
        )
    async with _session() as db:
        if doc_id and await db.get(Document, doc_id) is None:
            raise ToolError(f"文档不存在：{doc_id}")
        if node_id and doc_id:
            # A note anchored to a node that does not exist reads back as
            # "lost": the writer thinks it succeeded, the reader never sees
            # it. Refuse the anchor instead of storing a dangling pointer.
            exists = (
                await db.execute(
                    select(1).where(
                        TocNode.doc_id == doc_id, TocNode.node_id == node_id
                    )
                )
            ).first()
            if exists is None:
                raise ToolError(f"节点不存在：{node_id}（doc {doc_id}）")
        if chunk_id is not None:
            if not doc_id:
                raise ToolError("给了 chunk_id 就必须同时给 doc_id")
            exists = (
                await db.execute(
                    select(1).where(Chunk.id == chunk_id, Chunk.doc_id == doc_id)
                )
            ).first()
            if exists is None:
                raise ToolError(f"切片不存在：chunk {chunk_id}（doc {doc_id}）")
        task_id = await _notes.note_task_id(db, task_id, reply_to)
        if not task_id:
            task_id = await _task_id_for(
                db, ctx, task_id, body.splitlines()[0][:200]
            ) or ""
        if task_id and await db.get(Task, task_id) is None:
            raise ToolError(f"task not found: {task_id}")
        row = AgentNote(
            author=author,
            kind=kind if kind in ("note", "pitfall", "handoff") else "note",
            body=body,
            doc_id=doc_id or None,
            node_id=node_id or None,
            chunk_id=chunk_id,
            task_id=task_id or None,
            session_id=_log_session_id(ctx),
            reply_to=reply_to,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {
            "id": row.id,
            "author": row.author,
            "kind": row.kind,
            "body": row.body,
            "doc_id": row.doc_id,
            "node_id": row.node_id,
            "chunk_id": row.chunk_id,
            "task_id": row.task_id,
            "reply_to": row.reply_to,
            "session_id": row.session_id,
            "created_at": row.created_at,
        }


async def list_notes(
    doc_id: str = "",
    task_id: str = "",
    author: str = "",
    kind: str = "",
    include_retracted: bool = False,
    limit: int = 50,
) -> list[dict]:
    """Read hand-off notes, newest first. Check notes before redoing work
    another agent may have already done.

    kind="ingest" returns 入库备注 — a human's note written when the file
    was uploaded, explaining what it is and why it is in the library. It is
    read-only for agents; it is not a hand-off and cannot be edited.

    Pass ``task_id`` to read exactly the notes handed over for one task —
    the same task whose reads, cites and errata ``activity_list`` shows.

    A note corrected with note_update shows its current body and
    ``current_rev`` (e.g. 2); ``get_note_history`` returns the earlier
    versions. Retracted notes are hidden unless ``include_retracted=true``.
    """
    async with _session() as db:
        rows = await _notes.notes_list(
            db,
            doc_id=doc_id or None,
            task_id=task_id or None,
            author=author or None,
            kind=kind or None,
            limit=limit,
            include_retracted=include_retracted,
        )
        return [_notes.note_out(row) for row in rows]


async def task_timeline(task_id: str, limit: int = 200) -> dict:
    """One task's merged timeline: activities *and* hand-off notes.

    ``activity_list`` only reads the append-only ``activities`` table, so a
    hand-off written with ``add_note(kind='handoff', task_id=...)`` was
    invisible there. This tool merges both sources (the same view the Web
    task page shows). Use it before starting work on a task.
    """
    async with _session() as db:
        result = await _timeline.task_timeline(db, task_id, limit=limit)
    if result is None:
        raise ToolError(f"task not found: {task_id}")
    return result


async def delete_note(
    note_id: int, author: str, ctx: Context | None = None
) -> dict:
    """Delete your own note.

    Ownership is proven by the server-assigned session that wrote the note,
    not by the self-reported ``author`` name (which any client can claim).
    The ``author`` argument is kept for backwards compatibility and is only
    consulted for legacy notes that predate session stamping.

    入库备注 (kind="ingest") is human-owned and cannot be deleted by agents.
    """
    from sqlalchemy import delete

    async with _session() as db:
        row = await db.get(AgentNote, note_id)
        if row is None:
            return {"deleted": 0}
        if row.kind == "ingest":
            raise ToolError("入库备注由人类维护，agent 不能删除")
        caller_session = _log_session_id(ctx)
        if row.session_id:
            # Note carries a server-assigned session: only that session owns it.
            if caller_session is None or caller_session != row.session_id:
                raise ToolError("只能删除本连接（同一 session）写入的备注")
        elif row.author != author:
            # Legacy note without a session: fall back to the old name check.
            raise ToolError("只能删除自己写的备注（author 不匹配）")
        result = await db.execute(
            delete(AgentNote).where(AgentNote.id == note_id)
        )
        await db.commit()
        return {"deleted": result.rowcount}


@observed
async def note_update(
    note_id: int,
    body: str,
    reason: str = "",
    author: str = "",
    ctx: Context | None = None,
) -> dict:
    """Correct a hand-off note by appending a revision.

    The old body is kept in the revision chain — this is an erratum-style
    correction, not an overwrite. ``reason`` says why (e.g. "措辞校准").
    Any agent may correct a note: attribution and reason are recorded, and
    nothing is lost, so the one-call-one-connection identity problem does
    not make corrections impossible. 入库备注 is human-owned and refused.
    Read the chain with get_note_history(note_id).
    """
    text = (body or "").strip()
    if not text:
        raise ToolError("body 不能为空")
    who = author.strip() or runtime._client_name(ctx) or "anonymous"
    async with _session() as db:
        try:
            row = await _notes.note_update(
                db, note_id, text, author=who, reason=reason or None
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        await db.commit()
        await db.refresh(row)
        return _notes.note_out(row)


@observed
async def note_retract(
    note_id: int,
    reason: str = "",
    author: str = "",
    ctx: Context | None = None,
) -> dict:
    """Retract a note (hidden from the default list, history kept).

    Use it when the note is wrong as a whole rather than needing a
    correction — note_update is the better tool for a fixable mistake.
    Nothing is deleted: list_notes(include_retracted=true) and
    get_note_history still show it. 入库备注 is human-owned and refused.
    """
    who = author.strip() or runtime._client_name(ctx) or "anonymous"
    async with _session() as db:
        try:
            row = await _notes.note_retract(
                db, note_id, author=who, reason=reason or None
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        await db.commit()
        await db.refresh(row)
        return _notes.note_out(row)


async def get_note_history(note_id: int) -> dict:
    """Every version of a note: rev 1 (original) through the current one.

    Each revision carries body, author, reason and created_at. Use it when
    a note says it was corrected and you need to know what changed.
    """
    async with _session() as db:
        result = await _notes.note_history(db, note_id)
    if result is None:
        raise ToolError(f"note not found: {note_id}")
    return result
