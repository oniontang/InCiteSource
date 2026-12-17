"""MCP library tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from app.index import collections as _collections
from app.index.documents import library_overview as _library_overview
from app.index.documents import get_document as _get_document
from app.index.documents import get_toc as _get_toc
from app.index.documents import list_documents as _list_documents
from app.index.overview import overview as _overview
from app.mcp.runtime import _with_db, _tool_error
from app.mcp.observation import observed


@observed
async def library_overview(ctx: Context | None = None) -> dict:
    """Show document counts, type distribution, recent documents, and the
    collection (topic area) distribution."""
    return await _with_db(_library_overview)


@observed
async def overview(
    query: str = "",
    doc_ids: list[str] | None = None,
    limit: int = 10,
    ctx: Context | None = None,
) -> dict:
    """One compact overview of several documents: summary, keywords and top headings."""
    return await _with_db(
        lambda db: _overview(db, query=query, doc_ids=doc_ids or [], limit=limit)
    )


@observed
async def list_collections(ctx: Context | None = None) -> dict:
    """List the library's topic collections, with the description agents
    use to decide where a request belongs, and the unfiled document count.

    Call this first when a request is about a specific topic, then pass
    ``collection=`` (id or exact name) to search(), ask(), or
    list_documents(). A collection whose description is empty carries
    ``description_missing: true`` — its name is all you have to go on.
    """
    async def _run(db: AsyncSession) -> dict:
        rows = await _collections.list_collections(db)
        for row in rows:
            if not row["description"]:
                row["description_missing"] = True
        return {
            "collections": rows,
            "unassigned_doc_count": await _collections.unassigned_doc_count(db),
        }

    return await _with_db(_run)


@observed
async def list_documents(
    query: str = "",
    doc_type: str = "",
    limit: int = 20,
    collection: str = "",
    ctx: Context | None = None,
) -> list[dict]:
    """List documents, optionally filtered by title/filename, doc_type, or
    collection (topic area id/name, or "unassigned")."""
    return await _with_db(
        lambda db: _list_documents(
            db, query=query, doc_type=doc_type, limit=limit, collection=collection
        )
    )


@observed
async def get_document(doc_id: str, ctx: Context | None = None) -> dict:
    """Get document metadata, counts, and top-level TOC roots.

    Use this to verify an ingest: ``status`` (``ready`` / ``failed`` / …),
    ``parse_plan`` (how the file was parsed — text layer, OCR, Markdown
    direct), ``page_count`` / ``char_count``, and ``ingest_note`` (the
    入库备注 with its ``author``, so you can see who wrote it). ``toc_roots``
    lists top-level nodes; for the full tree use ``get_toc``.
    """
    return await _with_db(lambda db: _get_document(db, doc_id))


@observed
async def get_toc(doc_id: str, depth: int = 2, ctx: Context | None = None) -> dict:
    """Get the TOC tree. depth=2 returns roots and their children.

    Returns ``{"doc_id", "title", "status", "parse_plan", "ingest_note_id",
    "depth", "collection", "roots"}``. Each root and child is a node:
    ``{"node_id", "id", "parent_id", "level", "heading_num", "title",
    "heading_path", "page_start", "page_end", "pdf_page_start",
    "pdf_page_end", "chunk_start", "chunk_end", "summary", "source",
    "confidence", "children"}``. Use ``node_id`` with read_section.

    Page fields come in two forms: ``page_start``/``page_end`` are 0-based
    internal indices; ``pdf_page_start``/``pdf_page_end`` are the 1-based
    PDF pages you cite. Always cite ``pdf_page_*``.
    """
    if not (doc_id or "").strip():
        raise ToolError("doc_id 不能为空")
    depth = max(1, min(int(depth or 1), 4))

    async def _run(db: AsyncSession) -> dict:
        try:
            return await _get_toc(db, doc_id, depth=depth)
        except ValueError as exc:
            raise _tool_error(exc) from exc

    return await _with_db(_run)
