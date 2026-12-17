"""Hand-off notes, revision history and human ingest notes."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentNote, NoteRevision, utcnow_iso


# 入库备注: written by the human at upload time, one per document. Agents
# can read it (list_notes / get_document) but must never create, edit or
# delete it — the MCP tools enforce that. It is a human's description of
# what the file is and why it is in the library, which agents need before
# trusting its contents.
INGEST_NOTE_KIND = "ingest"
INGEST_NOTE_AUTHOR = "human"


def note_out(note: AgentNote) -> dict:
    return {
        "id": note.id,
        "author": note.author,
        "kind": note.kind,
        "body": note.body,
        "doc_id": note.doc_id,
        "node_id": note.node_id,
        "chunk_id": note.chunk_id,
        "task_id": note.task_id,
        "issue_id": note.issue_id,
        "session_id": note.session_id,
        "reply_to": note.reply_to,
        "current_rev": getattr(note, "current_rev", None) or 1,
        "revision_count": max(
            getattr(note, "current_rev", None) or 1,
            getattr(note, "revision_count", 0) or 0,
        ),
        "revised_at": getattr(note, "revised_at", None),
        "revised_by": getattr(note, "revised_by", None),
        "retracted_at": getattr(note, "retracted_at", None),
        "retracted_reason": getattr(note, "retracted_reason", None),
        "created_at": note.created_at,
    }


def revision_out(revision: NoteRevision) -> dict:
    return {
        "note_id": revision.note_id,
        "rev": revision.rev,
        "body": revision.body,
        "author": revision.author,
        "reason": revision.reason,
        "created_at": revision.created_at,
    }


async def note_task_id(
    db: AsyncSession, task_id: str | None, reply_to: int | None
) -> str | None:
    """An explicit task wins. Otherwise keep replies on the parent's timeline."""
    if not task_id and reply_to is not None:
        parent = await db.get(AgentNote, reply_to)
        if parent is not None and parent.task_id:
            return parent.task_id
    return task_id


def note_query(
    *, doc_id: str | None, task_id: str | None, author: str | None,
    kind: str | None, include_retracted: bool, issue_id: str | None = None,
):
    stmt = select(AgentNote).order_by(AgentNote.id.desc())
    if doc_id:
        stmt = stmt.where(AgentNote.doc_id == doc_id)
    if task_id:
        stmt = stmt.where(AgentNote.task_id == task_id)
    if author:
        stmt = stmt.where(AgentNote.author == author)
    if kind:
        stmt = stmt.where(AgentNote.kind == kind)
    if not include_retracted:
        stmt = stmt.where(AgentNote.retracted_at.is_(None))
    if issue_id:
        stmt = stmt.where(AgentNote.issue_id == issue_id)
    return stmt


async def notes_list(
    db: AsyncSession,
    doc_id: str | None = None,
    task_id: str | None = None,
    author: str | None = None,
    kind: str | None = None,
    limit: int = 50,
    include_retracted: bool = False,
) -> list[AgentNote]:
    """Hand-off notes, newest first, filterable by the work unit they belong to.

    ``task_id`` is the filter agents actually need ("what did the previous
    agent hand over on this task"). Without it the only way to find a
    hand-off was to scan every note in the library.

    Retracted notes are hidden by default (the correction should be what
    the next agent reads); ``include_retracted=True`` shows the record.
    """
    stmt = note_query(
        doc_id=doc_id, task_id=task_id, author=author, kind=kind,
        include_retracted=include_retracted,
    )
    stmt = stmt.limit(max(1, min(limit, 200)))
    rows = list((await db.execute(stmt)).scalars().all())
    if rows:
        counts = dict(
            (
                await db.execute(
                    select(NoteRevision.note_id, func.count())
                    .where(NoteRevision.note_id.in_([row.id for row in rows]))
                    .group_by(NoteRevision.note_id)
                )
            ).all()
        )
        for row in rows:
            row.revision_count = counts.get(row.id, 0)
    return rows


async def note_history(db: AsyncSession, note_id: int) -> dict | None:
    """One note's full revision chain plus its current state."""
    note = await db.get(AgentNote, note_id)
    if note is None:
        return None
    rows = list(
        (
            await db.execute(
                select(NoteRevision)
                .where(NoteRevision.note_id == note_id)
                .order_by(NoteRevision.rev)
            )
        ).scalars().all()
    )
    if not rows:
        # Legacy note from before the chain existed: its current body is the
        # first version. Synthesize it instead of writing on a read.
        rows = [
            NoteRevision(
                note_id=note.id,
                rev=1,
                body=note.body,
                author=note.author,
                reason=None,
                created_at=note.created_at,
            )
        ]
    return {
        "note": note_out(note),
        "revisions": [revision_out(row) for row in rows],
    }


async def note_update(
    db: AsyncSession,
    note_id: int,
    body: str,
    *,
    author: str,
    reason: str | None = None,
) -> AgentNote:
    """Append a new revision; the previous body stays in the chain.

    Any agent may correct a note — attribution and reason are recorded, and
    nothing is lost. (Deleting keeps the strict same-session ownership
    rule; correcting does not, because a one-call-one-connection client
    could never correct the note it wrote.)
    """
    note = await db.get(AgentNote, note_id)
    if note is None:
        raise ValueError(f"note not found: {note_id}")
    if note.kind == INGEST_NOTE_KIND:
        raise ValueError("入库备注由人类维护，agent 不能修改")
    text = (body or "").strip()
    if not text:
        raise ValueError("body 不能为空")
    now = utcnow_iso()
    previous = list(
        (
            await db.execute(
                select(NoteRevision)
                .where(NoteRevision.note_id == note_id)
                .order_by(NoteRevision.rev)
            )
        ).scalars().all()
    )
    if not previous:
        db.add(
            NoteRevision(
                note_id=note.id,
                rev=1,
                body=note.body,
                author=note.author,
                reason=None,
                created_at=note.created_at,
            )
        )
        last_rev = 1
    else:
        last_rev = previous[-1].rev
    rev = max(last_rev, note.current_rev or 1) + 1
    db.add(
        NoteRevision(
            note_id=note.id,
            rev=rev,
            body=text,
            author=author or "anonymous",
            reason=(reason or "").strip() or None,
            created_at=now,
        )
    )
    note.body = text
    note.current_rev = rev
    note.revised_at = now
    note.revised_by = author or "anonymous"
    await db.flush()
    return note


async def note_retract(
    db: AsyncSession,
    note_id: int,
    *,
    author: str,
    reason: str | None = None,
) -> AgentNote:
    """Hide a note from the default list without deleting its history."""
    note = await db.get(AgentNote, note_id)
    if note is None:
        raise ValueError(f"note not found: {note_id}")
    if note.kind == INGEST_NOTE_KIND:
        raise ValueError("入库备注由人类维护，agent 不能撤回")
    if note.retracted_at is None:
        note.retracted_at = utcnow_iso()
        note.retracted_reason = (reason or "").strip() or None
        note.revised_by = author or note.revised_by
    await db.flush()
    return note


async def ingest_note(db: AsyncSession, doc_id: str) -> AgentNote | None:
    """The document's single 入库备注, if one was written."""
    return (
        (
            await db.execute(
                select(AgentNote)
                .where(
                    AgentNote.doc_id == doc_id,
                    AgentNote.kind == INGEST_NOTE_KIND,
                )
                .order_by(AgentNote.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def upsert_ingest_note(
    db: AsyncSession,
    doc_id: str,
    body: str,
    author: str = INGEST_NOTE_AUTHOR,
    session_id: str | None = None,
) -> AgentNote | None:
    """Set (or clear, with an empty body) a document's 入库备注.

    One per document: a second write edits the existing row instead of
    appending another note, so the library list has a single value to show
    and edit. Every overwrite first keeps the replaced body as a
    ``NoteRevision``. That is unconditional on purpose: the writer's name is
    self-declared (an MCP handshake name, unverified), so a "same author,
    overwrite in place" shortcut would let a caller erase another writer's
    text by claiming their name.
    """
    text = (body or "").strip()
    row = await ingest_note(db, doc_id)
    if not text:
        if row is not None:
            await db.delete(row)
        return None
    if row is None:
        row = AgentNote(
            author=author,
            kind=INGEST_NOTE_KIND,
            body=text,
            doc_id=doc_id,
            session_id=session_id,
        )
        db.add(row)
    elif row.body != text:
        # Materialise rev 1 from the current body if no chain exists yet.
        existing_revs = (
            (
                await db.execute(
                    select(NoteRevision).where(NoteRevision.note_id == row.id)
                )
            )
            .scalars()
            .all()
        )
        if not existing_revs:
            db.add(
                NoteRevision(
                    note_id=row.id,
                    rev=1,
                    body=row.body,
                    author=row.author,
                    reason=None,
                    created_at=row.created_at,
                )
            )
            last_rev = 1
        else:
            last_rev = max(rev.rev for rev in existing_revs)
        rev = max(last_rev, row.current_rev or 1) + 1
        db.add(
            NoteRevision(
                note_id=row.id,
                rev=rev,
                body=text,
                author=author,
                reason=None
                if row.author == author
                else "入库备注改由 " + author + " 维护",
                created_at=utcnow_iso(),
            )
        )
        row.body = text
        row.author = author
        row.current_rev = rev
        row.revised_at = utcnow_iso()
        row.revised_by = author
        # The session belongs to the writer of the current body; carrying the
        # previous writer's stamp over would misattribute the text.
        row.session_id = session_id
    elif session_id:
        # Same text, but a new connection touched it: record who.
        row.session_id = session_id
    await db.flush()
    return row
