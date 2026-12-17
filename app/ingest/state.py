"""Document reservation, duplicate handling, progress and failure recording."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..db import session_factory
from ..models import Document, Namespace, new_uuid, utcnow_iso
from .provenance import build_run, record_run
from .formats import infer_doc_type


logger = logging.getLogger(__name__)


async def _ensure_namespace(db: AsyncSession, namespace: str) -> None:
    if await db.get(Namespace, namespace) is None:
        db.add(
            Namespace(
                id=namespace,
                kind="shared" if namespace == "shared" else "agent",
                description=None,
            )
        )
        await db.flush()


async def _set_doc_state(engine: AsyncEngine, doc_id: str, **fields) -> None:
    """Write live ingest state in its own committed transaction.

    Ingest runs in a child process; the queue endpoint is read by the web
    process, so a stage update only becomes visible once it is committed.
    The same commit also refreshes the ``ingest_jobs`` heartbeat: the child
    is the only writer of that heartbeat, so a parent that dies cannot make
    a dead child look alive.
    """
    async with session_factory(engine)() as db:
        doc = await db.get(Document, doc_id)
        if doc is None:
            return
        for key, value in fields.items():
            setattr(doc, key, value)
        doc.updated_at = utcnow_iso()
        now = utcnow_iso()
        # The job for this document is still active (its doc_id is only
        # written at the end), so match by content_hash. The child also
        # heartbeats on its own; this keeps the two in step at stage
        # boundaries.
        await db.execute(
            text(
                "UPDATE ingest_jobs SET heartbeat_at = :now, updated_at = :now "
                "WHERE status IN ('parsing','indexing') "
                "AND id = (SELECT id FROM ingest_jobs WHERE content_hash = :hash "
                "          AND status IN ('parsing','indexing') "
                "          ORDER BY created_at DESC LIMIT 1)"
            ),
            {"now": now, "hash": doc.content_hash},
        )
        await db.commit()


async def _mark_ingest_failed(engine: AsyncEngine, doc_id: str, exc: Exception) -> None:
    message = (str(exc) or exc.__class__.__name__)[:1000]
    try:
        await _set_doc_state(
            engine, doc_id, status="failed", stage="解析失败", progress=100, error=message
        )
    except Exception:
        logger.exception("could not mark document %s failed", doc_id)
    # Failures used to leave no provenance row, so the upstream message that
    # explains *why* (an OCR 5xx body, a corrupt-PDF detail) existed only in
    # the parent's log. Record it on the document's history instead.
    try:
        await _record_failure_run(engine, doc_id, exc)
    except Exception:
        logger.exception("could not record failed ingest run for %s", doc_id)


async def _record_failure_run(
    engine: AsyncEngine, doc_id: str, exc: Exception
) -> None:
    async with session_factory(engine)() as db:
        doc = await db.get(Document, doc_id)
        if doc is None:
            return
        run = build_run(
            doc,
            recorded_by="ingest",
            status="failed",
            error=(str(exc) or exc.__class__.__name__)[:4000],
        )
        await record_run(db, run)
        await db.commit()


async def _clear_derived_rows(db: AsyncSession, doc_id: str) -> None:
    for statement in (
        "DELETE FROM chunk_fts WHERE doc_id = :doc_id",
        "DELETE FROM doc_fts WHERE doc_id = :doc_id",
        "DELETE FROM resources WHERE doc_id = :doc_id",
        "DELETE FROM chunks WHERE doc_id = :doc_id",
        "DELETE FROM toc_nodes WHERE doc_id = :doc_id",
    ):
        await db.execute(text(statement), {"doc_id": doc_id})


async def _open_ingest_row(
    engine: AsyncEngine,
    path: Path,
    namespace: str,
    doc_type: str | None,
    doc_date: str | None,
    content_hash: str,
    plan: str,
    *,
    force: bool = False,
    title: str | None = None,
) -> tuple[str, Literal["skip", "ingest", "rebuild"]]:
    """Reserve new/retry rows, but keep a published version live during force."""
    Session = session_factory(engine)
    async with Session() as db:
        await _ensure_namespace(db, namespace)
        existing = (
            await db.execute(
                select(Document).where(
                    Document.namespace_id == namespace,
                    Document.content_hash == content_hash,
                )
            )
        ).scalar_one_or_none()
        if existing is not None and existing.status != "failed":
            if force and existing.status == "ready":
                return existing.id, "rebuild"
            return existing.id, "skip"
        if existing is not None:
            existing.status = "parsing"
            existing.error = None
            existing.stage = "准备解析"
            existing.progress = 5
            existing.parse_plan = plan
            existing.title = title or path.stem
            existing.filename = path.name
            existing.file_path = str(path)
            existing.doc_type = doc_type or infer_doc_type(path)
            existing.doc_date = doc_date
            existing.page_count = None
            existing.char_count = None
            existing.summary = None
            existing.keywords = None
            # A retry is a fresh run for the queue's elapsed-time display;
            # keeping the old timestamp would show hours of "已用时".
            existing.created_at = utcnow_iso()
            existing.updated_at = utcnow_iso()
            await _clear_derived_rows(db, existing.id)
            await db.commit()
            return existing.id, "ingest"

        doc = Document(
            id=new_uuid(),
            namespace_id=namespace,
            title=title or path.stem,
            filename=path.name,
            file_path=str(path),
            content_hash=content_hash,
            doc_type=doc_type or infer_doc_type(path),
            doc_date=doc_date,
            source="upload",
            status="parsing",
            stage="准备解析",
            progress=5,
            parse_plan=plan,
        )
        db.add(doc)
        try:
            await db.commit()
        except IntegrityError:
            # A concurrent ingest of the same bytes won the insert.
            await db.rollback()
            existing = (
                await db.execute(
                    select(Document).where(
                        Document.namespace_id == namespace,
                        Document.content_hash == content_hash,
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                raise
            return existing.id, "skip"
        return doc.id, "ingest"
