"""Repeatable data repairs for rows imported after a version was applied."""

from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# Same coarse values ingest writes. Kept local to avoid importing the
# pipeline (OCR/httpx stack) just to run a startup backfill.
_DOC_TYPE_BY_SUFFIX = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".xlsx": "xlsx",
    ".xls": "xlsx",
    ".csv": "csv",
    ".tsv": "csv",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".bmp": "image",
    ".tif": "image",
    ".tiff": "image",
    ".gif": "image",
}


async def needs_repair(conn: AsyncConnection) -> bool:
    """Unknown file types and unresolved name collisions need no writer lock."""
    rows = await conn.exec_driver_sql(
        "SELECT filename FROM documents WHERE doc_type IS NULL OR doc_type = ''"
    )
    if any(Path(name or "").suffix.lower() in _DOC_TYPE_BY_SUFFIX for name, in rows):
        return True
    if await conn.scalar(text(
        "SELECT 1 FROM collections WHERE name_key IS NULL OR name_key = '' LIMIT 1"
    )):
        return True
    if await conn.scalar(text(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_collections_name_key'"
    )):
        return False
    return not await _has_collisions(conn)


async def _has_collisions(conn: AsyncConnection) -> bool:
    return bool(await conn.scalar(text(
        "SELECT 1 FROM collections GROUP BY name_key HAVING COUNT(*) > 1 LIMIT 1"
    )))


async def repair_collections(conn: AsyncConnection) -> None:
    """Backfill casefolded keys and defer uniqueness while old names collide."""
    existing = (
        await conn.execute(
            text("SELECT id, name FROM collections WHERE name_key IS NULL OR name_key = ''")
        )
    ).all()
    for collection_id, name in existing:
        await conn.execute(
            text("UPDATE collections SET name_key = :key WHERE id = :id"),
            {"key": (name or "").strip().casefold(), "id": collection_id},
        )

    if await _has_collisions(conn):
        # A database written by the old code can hold "Job"/"job". Leave the
        # index off rather than failing every startup; the pre-check still
        # refuses new duplicates and the user can rename one.
        return
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_collections_name_key "
            "ON collections (name_key)"
        )
    )


async def backfill_doc_types(conn: AsyncConnection) -> int:
    """Fill ``documents.doc_type`` from the filename for older rows.

    Every document ingested before the ingest path inferred a type has
    ``doc_type = NULL``, so ``list_documents(doc_type=...)`` matched nothing
    and the overview reported 74 documents under "unknown". Only NULL/empty
    values are touched, so an explicitly set type is never overwritten.
    """
    rows = await conn.execute(
        text("SELECT id, filename FROM documents WHERE doc_type IS NULL OR doc_type = ''")
    )
    updated = 0
    for doc_id, filename in rows.all():
        doc_type = _DOC_TYPE_BY_SUFFIX.get(Path(filename or "").suffix.lower())
        if doc_type is None:
            continue
        await conn.execute(
            text("UPDATE documents SET doc_type = :doc_type WHERE id = :id"),
            {"doc_type": doc_type, "id": doc_id},
        )
        updated += 1
    return updated
