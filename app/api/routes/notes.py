from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.models import AgentNote, Document
from app.api.dependencies import app_session
from app.api.schemas import NoteIn, IngestNoteIn, NoteUpdateIn, NoteRetractIn
from app.activity import notes as activity_mod
from app.activity.models import Task


router = APIRouter()


# ── agent hand-off notes ──────────────────────────────────────

def _note_out(row) -> dict:
    return {
        "id": row.id,
        "author": row.author,
        "kind": row.kind,
        "body": row.body,
        "docId": row.doc_id,
        "nodeId": row.node_id,
        "chunkId": row.chunk_id,
        "taskId": row.task_id,
        "issueId": row.issue_id,
        "sessionId": row.session_id,
        "replyTo": row.reply_to,
        "currentRev": row.current_rev or 1,
        "revisedAt": row.revised_at,
        "revisedBy": row.revised_by,
        "retractedAt": row.retracted_at,
        "retractedReason": row.retracted_reason,
        "createdAt": row.created_at,
    }


@router.post("/api/notes")
async def api_note_add(request: Request, note: NoteIn) -> dict:
    async with app_session(request) as session:
        task_id = await activity_mod.note_task_id(session, note.task_id, note.reply_to)
        if note.doc_id and await session.get(Document, note.doc_id) is None:
            raise HTTPException(status_code=404, detail="document not found")
        if task_id and await session.get(Task, task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        row = AgentNote(
            author=note.author,
            kind=note.kind,
            body=note.body,
            doc_id=note.doc_id,
            node_id=note.node_id,
            chunk_id=note.chunk_id,
            task_id=task_id,
            issue_id=note.issue_id,
            session_id=note.session_id,
            reply_to=note.reply_to,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return _note_out(row)


@router.get("/api/notes")
async def api_notes(
    request: Request,
    doc_id: str | None = None,
    task_id: str | None = None,
    author: str | None = None,
    kind: str | None = None,
    issue_id: str | None = None,
    include_retracted: bool = False,
    limit: int = Query(default=50, le=200),
) -> dict:
    async with app_session(request) as session:
        stmt = activity_mod.note_query(
            doc_id=doc_id, task_id=task_id, author=author, kind=kind,
            issue_id=issue_id, include_retracted=include_retracted,
        ).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
    return {"notes": [_note_out(row) for row in rows]}


@router.get("/api/notes/{note_id}/history")
async def api_note_history(request: Request, note_id: int) -> dict:
    """Every version of a note (rev 1 through current)."""

    async with app_session(request) as session:
        result = await activity_mod.note_history(session, note_id)
    if result is None:
        raise HTTPException(status_code=404, detail="note not found")
    return result


@router.put("/api/notes/{note_id}")
async def api_note_update(request: Request, note_id: int, note: NoteUpdateIn) -> dict:
    """Append a revision (old body kept in the chain)."""

    async with app_session(request) as session:
        try:
            row = await activity_mod.note_update(
                session,
                note_id,
                note.body,
                author=note.author or "human",
                reason=note.reason or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        await session.refresh(row)
        return _note_out(row)


@router.post("/api/notes/{note_id}/retract")
async def api_note_retract(request: Request, note_id: int, note: NoteRetractIn) -> dict:
    """Hide a note from the default list without deleting its history."""

    async with app_session(request) as session:
        try:
            row = await activity_mod.note_retract(
                session,
                note_id,
                author=note.author or "human",
                reason=note.reason or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        await session.refresh(row)
        return _note_out(row)


@router.delete("/api/notes/{note_id}")
async def api_note_delete(request: Request, note_id: int) -> dict:
    """Delete one hand-off note, and the replies hanging off it.

    This is the human cleanup path for agent notes. 入库备注 is excluded:
    it is one row per document owned by whoever uploaded the file, and
    the only proper way to remove it is the ingest-note endpoint, which
    also clears what the library list shows.
    """
    from sqlalchemy import delete, select

    async with app_session(request) as session:
        row = await session.get(AgentNote, note_id)
        if row is None:
            raise HTTPException(status_code=404, detail="note not found")
        if row.kind == "ingest":
            raise HTTPException(
                status_code=400,
                detail="入库备注由人类维护，请在知识库或手记页编辑/清空",
            )
        # Collect the reply tree before deleting: replies have no FK to
        # their parent, so leaving them would render orphan threads.
        ids = [note_id]
        frontier = [note_id]
        while frontier:
            children = (
                await session.execute(
                    select(AgentNote.id).where(AgentNote.reply_to.in_(frontier))
                )
            ).scalars().all()
            fresh = [child for child in children if child not in ids]
            ids.extend(fresh)
            frontier = fresh
        await session.execute(delete(AgentNote).where(AgentNote.id.in_(ids)))
        await session.commit()
    return {"deleted": len(ids)}


@router.put("/api/documents/{doc_id}/ingest-note")
async def api_set_ingest_note(request: Request, doc_id: str, body: IngestNoteIn) -> dict:
    """Set or clear a document's 入库备注 (human-owned, one per document).

    Agents read this note through MCP (list_notes / get_document) and
    have no tool that writes it; this is the only edit path.
    """

    async with app_session(request) as session:
        if await session.get(Document, doc_id) is None:
            raise HTTPException(status_code=404, detail="document not found")
        row = await activity_mod.upsert_ingest_note(session, doc_id, body.body)
        await session.commit()
        if row is not None:
            await session.refresh(row)
        return {"note": _note_out(row) if row is not None else None}
