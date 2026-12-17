"""Write document and chunk indexes within the caller’s transaction."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Chunk, Document
from .terms import seg_index


async def index_doc_row(db: AsyncSession, doc: Document) -> None:
    """(Re)write the document-level FTS row (title / summary / keywords).

    Kept separate from ``index_document`` so an op that changes only the
    document row (``set_keywords``, ``set_summary``) refreshes exactly what
    the document filter and the zero-hit fallback read, without rebuilding
    every chunk row.
    """
    await db.execute(
        text("DELETE FROM doc_fts WHERE doc_id = :doc_id"), {"doc_id": doc.id}
    )
    await db.execute(
        text(
            """
            INSERT INTO doc_fts(title, summary, keywords, doc_id)
            VALUES (:title, :summary, :keywords, :doc_id)
            """
        ),
        {
            "title": seg_index(doc.title),
            "summary": seg_index(doc.summary or ""),
            "keywords": seg_index(doc.keywords or ""),
            "doc_id": doc.id,
        },
    )
    await db.flush()


def segment_chunks(chunks: list[Chunk]) -> list[tuple[str, str]]:
    """Tokenize before ingest starts its write transaction; IDs come from flush."""
    return [(seg_index(c.heading_path or ""), seg_index(c.content)) for c in chunks]


async def index_document(
    db: AsyncSession, doc: Document, chunks: list[Chunk], *,
    segmented: list[tuple[str, str]] | None = None,
) -> None:
    if segmented is None:
        segmented = segment_chunks(chunks)
    if len(segmented) != len(chunks):
        raise ValueError("FTS input count must match chunk count")
    await db.execute(
        text("DELETE FROM chunk_fts WHERE doc_id = :doc_id"), {"doc_id": doc.id}
    )
    insert = text(
        "INSERT INTO chunk_fts(title, heading, body, doc_id, node_id, chunk_id) "
        "VALUES (:title, :heading, :body, :doc_id, :node_id, :chunk_id)"
    )
    title = seg_index(doc.title)
    for start in range(0, len(chunks), 256):
        batch = [
            {
                "title": title,
                "heading": segmented[i][0],
                "body": segmented[i][1],
                "doc_id": doc.id,
                "node_id": chunk.node_id or "",
                "chunk_id": chunk.id,
            }
            for i, chunk in enumerate(chunks[start:start + 256], start)
        ]
        await db.execute(insert, batch)
    await index_doc_row(db, doc)
