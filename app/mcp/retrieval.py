"""MCP retrieval tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from app.activity import errata as _errata
from app.activity import usage as _usage
from app.index import collections as _collections
from app.index.ask import ask_question
from app.services.search import search_with_usage
from app.index import resources as _resources
from app.mcp.runtime import _bridge, _task_id_for, _session, _tool_error
from app.mcp.observation import observed


@observed
async def search(
    query: str,
    top_k: int = 8,
    collection: str = "",
    mode: str = "auto",
    filters: dict | None = None,
    doc_ids: list[str] | None = None,
    distinct_nodes: bool = True,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Section-first search with heading_path, page range, and chunk_ids.

    Returns ``{"results", "hint", "hints", "next", "empty_reason",
    "mode_requested", "mode_effective", "degraded", "mode_note", "filters",
    "channels_used", "scope"}``. Every hit carries its ``collection``
    ({"id","name"} or null when unfiled), the 0-based internal
    ``page_start/page_end``, and the agent-facing ``pdf_page_start`` /
    ``pdf_page_end`` (1-based PDF pages). Cite ``pdf_page_*``, not
    ``page_start``. ``printed_page_*`` are null until printed labels are
    stored. Results keep at most two hits per document and one hit per TOC
    node; pass ``distinct_nodes=false`` to see every matching chunk of a
    long section.

    ``mode`` is ``auto|lexical|semantic|hybrid``. Only lexical retrieval
    exists, so ``semantic`` / ``hybrid`` run lexical and say so with
    ``degraded=true`` and ``mode_note``.

    ``filters`` accepts document metadata only: ``doc_type``, ``source``,
    ``date_from``, ``date_to``, ``doc_ids``, ``doc_id`` (singular alias of
    ``doc_ids``). Unknown keys raise an error. ``doc_ids`` here narrows to
    those ids and intersects with ``filters``.

    Pass ``collection`` (id, exact name, or "unassigned") to narrow to one
    topic area; an unknown value falls back to a whole-library search and
    adds ``collection_note`` listing the valid collections. ``empty_reason``
    explains a zero-hit page (no_terms / collection_empty / filtered_out /
    scoped_miss / no_match); ``hints`` and ``next`` say what to try next.

    Every search is usage-logged (query, hits, ranks) for relevance
    feedback; call mark_used() on the chunk_ids you actually rely on.
    """
    query = (query or "").strip()
    if not query:
        raise ToolError("query 不能为空")
    top_k = max(1, min(int(top_k or 8), 12))
    async with _session() as db:
        try:
            payload = await search_with_usage(
                db, query, top_k=top_k, collection=collection, doc_ids=doc_ids,
                filters=filters, mode=mode, distinct_nodes=distinct_nodes,
                tool="search", actor_agent=actor_agent or None,
                fallback_to_library=True, shared_session=_bridge() is not None,
                resolve_task=lambda: _task_id_for(db, ctx, task_id, query),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        hits = payload["results"]
    if hits:
        try:
            async with _session() as db:
                per_hit = await _errata.errata_by_hit(db, hits)
            for hit, errata in zip(hits, per_hit):
                hit["errata"] = errata
        except Exception:
            pass
    if hits:
        try:
            async with _session() as db:
                await _resources.attach_resources(db, hits)
            for hit in hits:
                hit["figures"] = _resources.figures_of(hit)
        except Exception:
            pass
    return payload


@observed
async def ask(
    question: str,
    top_k: int = 3,
    max_chars: int = 1200,
    collection: str = "",
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Extractive answer with section citations.

    Every citation carries the 0-based internal ``page_start/page_end`` and
    the 1-based ``pdf_page_start/pdf_page_end``; cite ``pdf_page_*`` (the
    same field search and read_section expose), not ``page_start``.

    ``collection`` narrows retrieval to one topic area (id, exact name, or
    "unassigned"). Citations carry their ``collection``; a zero-hit scoped
    answer explains which collections do have hits. Retrieval is
    usage-logged like search; the answer carries confirmed errata for the
    cited sections under "errata".
    """
    # Clamp like search: an unclamped/negative top_k or max_chars would let a
    # caller pull far more than intended (top_k=-1, max_chars=-1, huge values).
    top_k = max(1, min(int(top_k or 3), 12))
    max_chars = max(200, min(int(max_chars or 1200), 20000))
    collection = str(collection or "")
    async with _session() as db:
        try:
            result = await ask_question(
                db, question, top_k=top_k, max_chars=max_chars, collection=collection
            )
        except _collections.CollectionNotFound as exc:
            raise _tool_error(exc) from exc
        hits = result.get("hits", [])
        try:
            await _usage.usage_log_write(
                db, question, "ask", hits,
                actor_agent=actor_agent or None,
                task_id=await _task_id_for(db, ctx, task_id, question),
            )
        except Exception:
            pass
        try:
            errata = await _errata.confirmed_errata_hint(db, hits)
        except Exception:
            errata = []
        await db.commit()
    if errata:
        result["errata"] = errata
    anchors = [*result.get("citations", []), *result.get("hits", [])]
    if anchors:
        try:
            async with _session() as db:
                await _resources.attach_resources(db, anchors)
            for anchor in anchors:
                anchor["figures"] = _resources.figures_of(anchor)
        except Exception:
            pass
    return result


@observed
async def mark_used(
    chunk_id: int,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Flag a retrieved chunk as actually used in your answer/work.
    usage_log rows start used=0; marking them builds the signal for
    which InCiteSource content genuinely helps (future relevance weighting).
    """
    async with _session() as db:
        effective_task = await _task_id_for(db, ctx, task_id, "标记使用")
        marked = await _usage.mark_used(db, chunk_id, actor_agent, effective_task)
        await db.commit()
        return {"marked": marked}
