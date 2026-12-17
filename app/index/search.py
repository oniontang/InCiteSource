"""Apply search scope and assemble results, hints and follow-up actions."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from ..textnorm import normalize_encoding_artifacts
from .collections import UNASSIGNED, Scope, doc_ids_in_scope, resolve_scope
from .sections import extract_section_numbers
from .terms import seg_query
from .filters import doc_ids_for_filters
from .lexical import search_chunks


def _scope_out(scope: Scope) -> dict:
    return {
        "collection": (
            {"id": scope.collection.id, "name": scope.collection.name}
            if scope.collection is not None
            else None
        ),
        "unassigned": scope.unassigned,
    }


def _scope_label(scope: Scope) -> str:
    if scope.collection is not None:
        return scope.collection.name
    return UNASSIGNED


async def scoped_miss_status(
    db: AsyncSession, query: str, scope: Scope, top_k: int = 3
) -> tuple[str | None, bool]:
    """Return ``(hint, has_hits_elsewhere)`` for a zero-hit scoped search.

    ``has_hits_elsewhere`` distinguishes "wrong collection" (``scoped_miss``)
    from "the library has nothing" (``no_match``): the hint text alone is not
    enough to tell the two apart reliably.
    """
    if not scope.active:
        return None, False
    label = _scope_label(scope)
    elsewhere = await search_chunks(db, query, top_k=max(1, top_k))
    counts: dict[str, int] = {}
    for hit in elsewhere:
        collection = hit.get("collection")
        name = collection["name"] if collection else UNASSIGNED
        counts[name] = counts.get(name, 0) + 1
    if not counts:
        return (
            f"0 hits in collection '{label}'. No other collection has hits "
            "either; try a shorter query or a section number.",
            False,
        )
    listing = ", ".join(f"{name} ({count})" for name, count in counts.items())
    return (
        f"0 hits in collection '{label}'. Other collections with hits: "
        f"{listing}. Re-run without collection, or pick another.",
        True,
    )


async def scoped_miss_hint(
    db: AsyncSession, query: str, scope: Scope, top_k: int = 3
) -> str | None:
    """Explain a zero-hit scoped search by naming where the hits actually are.

    An agent that picked the wrong collection would otherwise read an empty
    result as "the library has nothing". This re-runs the same query
    unscoped (full merge, including doc-level fallback hits) and counts hits
    per collection, so the counts match what the agent sees after dropping
    the filter.
    """
    hint, _ = await scoped_miss_status(db, query, scope, top_k)
    return hint


_SEARCH_MODES = ("auto", "lexical", "semantic", "hybrid")
_SEMANTIC_MODES = frozenset({"semantic", "hybrid"})
_MODE_NOTE = "语义通道尚未启用，本次按 lexical 执行；结果仍带页码引用。"


def _decorate_pages(hits: list[dict]) -> list[dict]:
    """Add the agent-facing page fields to every hit, on every channel.

    ``page_start/page_end`` keep their internal 0-based PDF-index meaning.
    ``pdf_page_*`` are the 1-based pages an agent should cite; the printed
    labels are not stored yet, so ``printed_page_*`` stay null.
    """
    for hit in hits:
        page_start = hit.get("page_start")
        page_end = hit.get("page_end")
        hit["pdf_page_start"] = (
            page_start + 1 if isinstance(page_start, int) else None
        )
        hit["pdf_page_end"] = (
            page_end + 1 if isinstance(page_end, int) else None
        )
        hit["printed_page_start"] = None
        hit["printed_page_end"] = None
    return hits


def _channels_used(hits: list[dict]) -> list[str]:
    return list(
        dict.fromkeys(
            hit.get("match_type") for hit in hits if hit.get("match_type")
        )
    )


def _next_steps(hits: list[dict]) -> list[dict]:
    """Deterministic next calls: up to two section reads plus the TOC."""
    steps: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for hit in hits:
        node_id = hit.get("node_id")
        if not node_id:
            continue
        key = (hit["doc_id"], node_id)
        if key in seen:
            continue
        seen.add(key)
        steps.append(
            {
                "tool": "read_section",
                "args": {"doc_id": hit["doc_id"], "node_id": node_id},
            }
        )
        if len(steps) >= 2:
            break
    if hits and len(steps) < 3:
        steps.append({"tool": "get_toc", "args": {"doc_id": hits[0]["doc_id"]}})
    return steps[:3]


def _limit_per_doc(
    results: list[dict],
    distinct_docs: int | None = 2,
    distinct_nodes: bool = True,
) -> list[dict]:
    """Cap hits per document and per TOC node.

    ``distinct_docs`` caps how many hits a single document may contribute;
    ``None`` disables it. ``distinct_nodes`` keeps one chunk per section:
    two chunks of the same "2.1 Models" node are near-duplicates in a
    results page, and the second one pushes a different section off the
    page. Exact section/title hits (route channels that answer "where is
    X") are kept whole regardless — the caps only trim the BM25 body tail.
    Order is preserved.
    """
    if distinct_docs is None and not distinct_nodes:
        return results
    counts: dict[str, int] = {}
    seen_nodes: set[tuple[str, str]] = set()
    kept: list[dict] = []
    for hit in results:
        doc_id = hit.get("doc_id")
        match_type = hit.get("match_type")
        routed = match_type in {"section", "title"}
        if doc_id and not routed:
            if distinct_docs is not None and counts.get(doc_id, 0) >= distinct_docs:
                continue
            node_id = hit.get("node_id")
            if distinct_nodes and node_id:
                key = (doc_id, node_id)
                if key in seen_nodes:
                    continue
                seen_nodes.add(key)
            counts[doc_id] = counts.get(doc_id, 0) + 1
        kept.append(hit)
    return kept


async def _miss_hints(
    db: AsyncSession,
    query: str,
    scope: Scope,
    filters: dict,
    results: list[dict],
) -> list[str]:
    """Deterministic zero-hit advice; no LLM, no retries."""
    if results:
        # A successful search gets no forced advice, so ``hint`` stays null
        # for callers that rely on the legacy contract.
        return []
    hints: list[str] = []
    if scope.active:
        hint = await scoped_miss_hint(db, query, scope)
        if hint:
            hints.append(hint)
    if filters:
        rendered = ", ".join(f"{key}={value!r}" for key, value in filters.items())
        hints.append(
            f"filters 把结果过滤空了：{rendered}；去掉 filters 或放宽日期。"
        )
    if not scope.active and not filters:
        if extract_section_numbers(query):
            hints.append(
                "章节号没命中；先 get_toc(doc_id) 确认编号，或改用标题关键词。"
            )
        else:
            hints.append("换更短的词、同义词，或用文档里的英文/缩写再试。")
    return hints


async def scoped_search(
    db: AsyncSession,
    query: str,
    top_k: int = 8,
    collection: str = "",
    doc_ids: list[str] | None = None,
    filters: dict | None = None,
    mode: str = "auto",
    distinct_docs: int | None = 2,
    distinct_nodes: bool = True,
) -> dict:
    """Search, optionally narrowed by collection and metadata filters.

    ``distinct_docs`` caps how many hits a single document may contribute
    (default 2), so one document never floods a results page; ``None``
    disables the cap. ``distinct_nodes`` (default true) keeps one chunk per
    TOC node. Exact section/title hits are kept whole — the caps only trim
    the BM25 body tail, which is where one document can dominate.
    ``mode`` accepts ``auto|lexical|semantic|hybrid`` (an unknown value is a
    ``ValueError``; the MCP layer turns it into a ToolError). Only lexical
    retrieval exists this round, so every mode runs the lexical pass:
    ``semantic`` / ``hybrid`` report ``degraded=True`` and explain in
    ``mode_note`` instead of pretending to be semantic.

    Returns ``results`` / ``hint`` / ``scope`` (backward compatible) plus
    ``hints`` / ``next`` / ``empty_reason`` / ``mode_*`` / ``filters`` /
    ``channels_used``. ``hint`` is ``hints[0]`` when there is one. Every
    hit carries ``pdf_page_*`` (1-based PDF pages) alongside the unchanged
    0-based internal ``page_start/page_end``; ``printed_page_*`` are null.

    Metadata ``filters`` resolve to a document set (``doc_ids_for_filters``)
    and are intersected with any explicit ``doc_ids``. Supplying either one
    means the caller already fixed the scope, so identifier routing is
    disabled (``search_chunks`` sees ``doc_ids`` not None). A collection
    alone keeps routing working through ``scope_doc_ids``.
    """
    requested = str(mode or "auto").strip().lower()
    if requested not in _SEARCH_MODES:
        raise ValueError("mode 必须是 auto|lexical|semantic|hybrid")
    degraded = requested in _SEMANTIC_MODES
    mode_note = _MODE_NOTE if degraded else None

    if filters is not None and not isinstance(filters, dict):
        raise ValueError("filters 必须是对象（dict）")
    filters = filters or {}
    echo_filters = dict(filters)

    scope = await resolve_scope(db, collection)
    scope_ids = await doc_ids_in_scope(db, scope)
    filter_ids = await doc_ids_for_filters(db, filters)

    def _envelope(
        results: list[dict], empty_reason: str | None, hints: list[str]
    ) -> dict:
        results = _limit_per_doc(results, distinct_docs, distinct_nodes)
        results = _decorate_pages(results)
        return {
            "results": results,
            "hint": hints[0] if hints else None,
            "hints": hints,
            "next": _next_steps(results),
            "empty_reason": empty_reason,
            "mode_requested": requested,
            "mode_effective": "lexical",
            "degraded": degraded,
            "mode_note": mode_note,
            "filters": echo_filters,
            "channels_used": _channels_used(results),
            "scope": _scope_out(scope),
        }

    async def _empty(reason: str) -> dict:
        hints = await _miss_hints(db, query, scope, filters, [])
        return _envelope([], reason, hints)

    # An empty collection is a real dead end: return nothing, never the
    # whole library.
    if scope.active and not scope_ids:
        return await _empty("collection_empty")
    # A filter that matched no document is likewise a dead end.
    if filter_ids == []:
        return await _empty("filtered_out")

    has_explicit = doc_ids is not None or filter_ids is not None
    combined: list[str] | None = None
    if doc_ids is not None:
        combined = list(dict.fromkeys(doc_ids))
    if filter_ids is not None:
        allowed = set(filter_ids)
        combined = (
            filter_ids
            if combined is None
            else [doc_id for doc_id in combined if doc_id in allowed]
        )
    if has_explicit and scope_ids is not None:
        allowed = set(scope_ids)
        combined = [doc_id for doc_id in (combined or []) if doc_id in allowed]
    # Empty intersection: the caller's own scope excluded everything, so
    # short-circuit here rather than passing [] (which flips identifier
    # routing off and could silently widen a section query).
    if has_explicit and not combined:
        return await _empty("filtered_out")

    if has_explicit:
        results = await search_chunks(
            db, query, top_k=top_k, doc_ids=combined, scope_doc_ids=None
        )
    else:
        results = await search_chunks(
            db, query, top_k=top_k, doc_ids=None, scope_doc_ids=scope_ids
        )

    empty_reason: str | None = None
    if not results:
        if not seg_query(normalize_encoding_artifacts(query or "")):
            empty_reason = "no_terms"
        elif scope.active:
            # "Wrong collection" only when the same query does hit somewhere
            # else; otherwise the library genuinely has nothing.
            _hint, has_elsewhere = await scoped_miss_status(db, query, scope)
            empty_reason = "scoped_miss" if has_elsewhere else "no_match"
        else:
            empty_reason = "no_match"
    hints = await _miss_hints(db, query, scope, filters, results)
    return _envelope(results, empty_reason, hints)
