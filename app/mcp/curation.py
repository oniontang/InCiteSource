"""MCP curation tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp import runtime
from app.mcp.runtime import _session, _with_db
from app.mcp.observation import observed


# ── curator tool surface (ADR-0002 §5) ──
#
# These wrap ``app.curation.dispatch`` — the same implementation the curator's
# in-process loop calls. Acceptance: a propose_ops call through MCP and
# through dispatch returns byte-identical results.


async def _curation_call(doc_id: str, name: str, args: dict | None = None) -> dict:
    from app.curation.dispatch import Dispatcher

    settings = runtime.get_settings()
    async with _session() as db:
        dispatcher = Dispatcher(db, settings.incite_data_dir, doc_id)
        try:
            result = await dispatcher.dispatch(name, args or {})
        except Exception as exc:  # DispatchError and tool-level errors
            raise ToolError(str(exc)) from exc
        await db.commit()
    return result


async def get_pages_overview(doc_id: str, start: int = 0, limit: int = 60) -> dict:
    """Survey pages cheaply: per-page block count, label mix, chars,
    whether the page is a printed TOC page, and figure count."""
    return await _curation_call(doc_id, "get_pages_overview", {"start": start, "limit": limit})


async def get_page_blocks(doc_id: str, pages: list[int]) -> dict:
    """Typed OCR blocks for specific pages. ``label`` is the OCR label
    verbatim; ``bbox`` is not a font-size proxy."""
    return await _curation_call(doc_id, "get_page_blocks", {"pages": pages})


async def get_page_text(doc_id: str, pages: list[int]) -> dict:
    """Plain text of specific pages, cheaper than the block stream."""
    return await _curation_call(doc_id, "get_page_text", {"pages": pages})


async def get_chunks(doc_id: str, node_id: str = "", limit: int = 100, offset: int = 0) -> dict:
    """Slice list: index, node, pages, char count, 80-char preview."""
    # Clamp: limit=-1 would return every slice, and a huge limit would too;
    # offset<0 is meaningless. Keep a sane window like the other list tools.
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    return await _curation_call(
        doc_id, "get_chunks", {"node_id": node_id, "limit": limit, "offset": offset}
    )


@observed
async def find_similar(doc_id: str, ctx: Context | None = None) -> dict:
    """Find near-duplicates of a document already in the library.

    Returns ``{"doc_id", "similar": [...], "duplicate_hint"}``. A match is
    either the same document designation (a strong match) or a close SimHash
    (the same content with different bytes — e.g. a re-taken screenshot).
    Use it before ingesting a file you suspect is already present.
    """
    from sqlalchemy import select

    from app.index import similarity as _similarity
    from app.models import Document

    async def _run(db: AsyncSession) -> dict:
        doc = await db.get(Document, doc_id)
        if doc is None:
            raise ToolError(f"文档不存在：{doc_id}")
        await _similarity.ensure_fingerprint(db, doc)
        candidates = (
            (
                await db.execute(
                    select(Document)
                    .where(
                        Document.namespace_id == doc.namespace_id,
                        Document.id != doc.id,
                        Document.status == "ready",
                    )
                    .order_by(Document.updated_at.desc())
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        for row in candidates:
            if not row.simhash:
                try:
                    await _similarity.ensure_fingerprint(db, row)
                except Exception:
                    pass
        similar = _similarity.similar_to(
            title=doc.title,
            body=await _similarity.body_head(db, doc.id),
            simhash=doc.simhash,
            candidates=[
                {"doc_id": row.id, "title": row.title, "simhash": row.simhash}
                for row in candidates
            ],
        )
        return {
            "doc_id": doc.id,
            "similar": similar,
            "duplicate_hint": any(item["strong"] for item in similar),
        }

    return await _with_db(_run)


async def get_quality(doc_id: str = "") -> dict:
    """Quality issues (the same enumeration the quality page shows)."""
    return await _curation_call(doc_id or "", "get_quality", {})


async def list_quality_signals(days: int = 7, limit: int = 20) -> dict:
    """Library-wide read-only patrol signals.

    Quality issues grouped by kind, zero-hit queries, documents searched but
    never marked used, proposals waiting for a human, recent automatic
    rollbacks and errata counts. Use it to find what deserves attention; it
    changes nothing.
    """
    return await _curation_call(
        "", "list_quality_signals", {"days": days, "limit": limit}
    )


async def get_search_signals(doc_id: str, days: int = 7) -> dict:
    """Zero-hit queries that may be about this document, with current keywords
    and the shared terms. A lead for ``set_keywords``, not a verdict."""
    return await _curation_call(
        doc_id, "get_search_signals", {"days": days}
    )


async def get_usage(doc_id: str) -> dict:
    """Usage aggregates: queries that surfaced this document, mark_used rate."""
    return await _curation_call(doc_id, "get_usage", {})


async def get_toc_nodes(doc_id: str) -> dict:
    """Flat TOC node list: id, parent, level, number, title, pages, source."""
    return await _curation_call(doc_id, "get_toc_nodes", {})


async def get_printed_toc_llm(doc_id: str, use_cache: bool = True) -> dict:
    """An LLM reading of the printed TOC, to compare against the stored one.

    Returns entries with printed page, resolved page index and level. Use it
    when the stored TOC looks wrong and you want a second opinion on what the
    document's own contents page says. Requires a configured LLM endpoint;
    without one it reports available=false rather than failing.
    """
    return await _curation_call(doc_id, "get_printed_toc_llm", {"use_cache": use_cache})


async def request_toc_rebuild(
    doc_id: str, reason: str, node_id: str = ""
) -> dict:
    """File a 纲目复审 work order when the TOC structure itself is wrong.

    Writes a task (kind ``gangmu-review``) plus a hand-off note; changes no
    content. 纲目 re-derives the subtree and files a proposal for human
    approval. Use this instead of patching a structural error with set_page.
    """
    return await _curation_call(
        doc_id,
        "request_toc_rebuild",
        {"node_id": node_id, "reason": reason},
    )


async def propose_ops(doc_id: str, ops: list[dict], rationale: str = "") -> dict:
    """Submit a fix program. Each op is validated; the response says
    accepted / pending_human / dropped, with a reason for every drop."""
    return await _curation_call(doc_id, "propose_ops", {"ops": ops, "rationale": rationale})


async def get_proposal(doc_id: str, proposal_id: str) -> dict:
    """Read a proposal's verdict and per-op outcomes."""
    return await _curation_call(doc_id, "get_proposal", {"proposal_id": proposal_id})
