"""Retrieve and rank lexical, section and title matches."""

from __future__ import annotations

import re
import sqlite3

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Chunk, Document
from ..textnorm import normalize_encoding_artifacts
from .collections import collections_by_doc
from .seg import is_cjk as _is_cjk
from .sections import (
    doc_ids_from_query,
    extract_section_numbers,
    is_pure_section_query,
    section_hits,
    title_echo,
    title_hits,
)
from .terms import (
    _expand_synonyms,
    _GENERIC_TOKENS,
    IDENT_RE,
    seg_query,
    _quote,
    build_match,
    build_doc_match,
    _build_match,
)


_HIGHLIGHT_RUN_RE = re.compile(r"(?:<b>[^<]*</b>(?:\s+|$))+")
_HIGHLIGHT_TERM_RE = re.compile(r"<b>([^<]*)</b>")


def dedupe_highlight(snippet: str) -> str:
    """Drop overlapping highlights FTS5 emits for one matched word.

    ``build_match`` ORs every search-mode subword of the query
    ("熟练掌握" contributes "熟练", "掌握", "熟练掌握"), and ``snippet()``
    wraps each token it matched. Because indexing joins tokens with spaces,
    the result reads "不 <b>要求</b> <b>熟练</b> <b>掌握</b> <b>熟练掌握</b>…".

    Within each run of adjacent highlights, if a consecutive group of short
    terms concatenates to exactly one longer term in the same run, drop the
    short ones. "要求" is kept: it is not a prefix of any longer term.
    """
    if "<b>" not in (snippet or ""):
        return snippet

    def _fix_run(match: re.Match) -> str:
        run = match.group(0)
        terms = _HIGHLIGHT_TERM_RE.findall(run)
        if len(terms) < 2:
            return run
        drop: set[int] = set()
        for i in range(len(terms)):
            for j in range(i + 2, len(terms) + 1):
                joined = "".join(terms[i:j])
                if joined in terms and joined not in terms[i:j]:
                    # terms[i:j] is the short pieces of a longer term that
                    # also appears in this run: they are redundant.
                    drop.update(range(i, j))
        if not drop:
            return run
        kept = [
            f"<b>{term}</b>"
            for index, term in enumerate(terms)
            if index not in drop
        ]
        trailing = run[len(run.rstrip()):]
        return " ".join(kept) + trailing

    return _HIGHLIGHT_RUN_RE.sub(_fix_run, snippet)


def _row_to_hit(row, match_type: str) -> dict:
    """Shape a SQL row into a section-first citation result."""
    page_start = row.get("page_start")
    page_end = row.get("page_end")
    chunk_page_start = row.get("chunk_page_start")
    chunk_page_end = row.get("chunk_page_end")
    if page_start is None:
        page_start = chunk_page_start
    if page_end is None:
        page_end = chunk_page_end
    return {
        "chunk_id": row["chunk_id"],
        "chunk_ids": [row["chunk_id"]],
        "doc_id": row["doc_id"],
        "node_id": row.get("node_id"),
        "heading_num": row.get("heading_num"),
        "heading_path": row.get("heading_path") or "",
        "title": row.get("title"),
        "page_start": page_start,
        "page_end": page_end,
        "chunk_page_start": chunk_page_start,
        "chunk_page_end": chunk_page_end,
        "snippet": dedupe_highlight(row.get("snippet") or ""),
        "score": float(row.get("score") or 0.0),
        "match_type": match_type,
    }


async def search_doc_ids(
    db: AsyncSession, query: str, limit: int = 1000
) -> list[str]:
    """Document-level match over title and keywords (``doc_fts``).

    This is the document filter behind ``list_documents`` and the web
    library's 「筛选文档」. It answers "which documents are about X", so it
    covers the keywords the ingest step generates.

    The ``summary`` column is deliberately excluded. The summary is the
    first ~300 chars of the body, and documents in a series often open
    with the same preamble listing every part name — so a topic word
    appears in all of their summaries while only the part actually about
    it is relevant. Keywords are extracted from the same text but TF-IDF
    ranked, so the part's own topic wins over the shared boilerplate.
    """
    match = build_doc_match(query)
    if not match:
        return []
    # Column filter keeps summary out of the match itself, not just the score.
    sql = (
        "SELECT doc_id FROM doc_fts WHERE doc_fts MATCH :q "
        "ORDER BY bm25(doc_fts, 3.0, 1.0, 2.0) ASC LIMIT :k"
    )
    try:
        rows = (
            await db.execute(
                text(sql),
                {"q": f"{{title keywords}} : ({match})", "k": limit},
            )
        ).mappings().all()
    except (OperationalError, sqlite3.OperationalError):
        return []
    return [row["doc_id"] for row in rows]


async def _like_search(
    db: AsyncSession, query: str, top_k: int, doc_ids: list[str] | None
) -> list[dict]:
    sql = (
        "SELECT c.id AS chunk_id, c.doc_id, c.node_id, "
        "substr(c.content, 1, 240) AS snippet, 0.0 AS score, "
        "c.chunk_index, c.page_start AS chunk_page_start, "
        "c.page_end AS chunk_page_end, "
        "t.heading_num, t.heading_path, t.title, t.page_start, t.page_end "
        "FROM chunks c "
        "LEFT JOIN toc_nodes t "
        "ON t.doc_id = c.doc_id AND t.node_id = c.node_id "
        "WHERE c.content LIKE :like"
    )
    params: dict = {"like": f"%{query}%", "k": top_k}
    if doc_ids:
        placeholders = ", ".join(f":did_{i}" for i in range(len(doc_ids)))
        sql += f" AND c.doc_id IN ({placeholders})"
        for i, doc_id in enumerate(doc_ids):
            params[f"did_{i}"] = doc_id
    sql += " ORDER BY c.chunk_index LIMIT :k"
    rows = (await db.execute(text(sql), params)).mappings().all()
    return [_row_to_hit(row, "like") for row in rows]


async def _bm25_search(
    db: AsyncSession,
    query: str,
    match: str,
    top_k: int,
    doc_ids: list[str] | None,
) -> list[dict]:
    sql = (
        "SELECT chunk_fts.chunk_id, chunk_fts.doc_id, chunk_fts.node_id, "
        "snippet(chunk_fts, 2, '<b>', '</b>', '…', 24) AS snippet, "
        # bm25 is negative (more negative = better). Multiplying an
        # apparatus chunk's score by 0.25 moves it toward 0, i.e. below
        # body chunks, while still letting it fill a page when nothing
        # better exists.
        f"bm25(chunk_fts, 3.0, 2.0, 1.0) * "
        f"CASE WHEN {_APPARATUS_SQL} THEN 0.25 ELSE 1.0 END AS score, "
        "c.chunk_index, c.page_start AS chunk_page_start, "
        "c.page_end AS chunk_page_end, "
        "t.heading_num, t.heading_path, t.title, t.page_start, t.page_end "
        "FROM chunk_fts "
        "LEFT JOIN chunks c ON c.id = chunk_fts.chunk_id "
        "LEFT JOIN toc_nodes t "
        "ON t.doc_id = chunk_fts.doc_id AND t.node_id = chunk_fts.node_id "
        "WHERE chunk_fts MATCH :q"
    )
    params: dict = {"q": match, "k": top_k}
    if doc_ids:
        placeholders = ", ".join(f":did_{i}" for i in range(len(doc_ids)))
        sql += f" AND chunk_fts.doc_id IN ({placeholders})"
        for i, doc_id in enumerate(doc_ids):
            params[f"did_{i}"] = doc_id
    sql += " ORDER BY score ASC LIMIT :k"

    try:
        rows = (await db.execute(text(sql), params)).mappings().all()
    except (OperationalError, sqlite3.OperationalError):
        return await _like_search(db, query, top_k, doc_ids)
    return [_row_to_hit(row, "bm25") for row in rows]


async def search_chunks(
    db: AsyncSession,
    query: str,
    top_k: int = 8,
    doc_ids: list[str] | None = None,
    scope_doc_ids: list[str] | None = None,
) -> list[dict]:
    """Search chunks, optionally narrowed to a topic collection.

    ``scope_doc_ids`` is the collection's document set: ``None`` means no
    collection filter, ``[]`` means the collection is empty and must return
    nothing (never fall back to a whole-library search). Every hit carries
    its ``collection`` so callers can see where it came from.
    """
    hits = await _search_chunks(
        db, query, top_k=top_k, doc_ids=doc_ids, scope_doc_ids=scope_doc_ids
    )
    if not hits:
        return hits
    mapping = await collections_by_doc(db, [hit["doc_id"] for hit in hits])
    for hit in hits:
        hit["collection"] = mapping.get(hit["doc_id"])
    return hits


_FRONT_MATTER_RE = re.compile(
    r"参考文献|参考资料|引用文献|索引|目录|前言|封面|版权"
    r"|references?|bibliography|appendix|appendices|supplement"
    r"|additional results|frequently asked|faq|trajector",
    re.IGNORECASE,
)


def _is_appendix_letter(text: str | None) -> bool:
    """True for a heading or path that starts with a lone appendix letter.

    "H Retrieval Collapse" / "D Trajectories > D.1 FEVER" are appendices;
    the title alone often contains no word the regex can see.
    """
    value = (text or "").strip()
    if not value:
        return False
    first = value.split(" ", 1)[0].split(">", 1)[0].strip()
    return len(first) == 1 and first.isascii() and first.isupper()


def _is_front_matter(hit: dict) -> bool:
    """A chapter that is apparatus, not body text (references, appendix, …)."""
    text = " ".join(
        [hit.get("heading_path") or "", hit.get("title") or ""]
    )
    if _FRONT_MATTER_RE.search(text):
        return True
    return _is_appendix_letter(hit.get("heading_path")) or _is_appendix_letter(
        hit.get("title")
    )


# Appendix / references / FAQ chunks are apparatus: useful, but a query
# should reach the body section first. The SQL condition mirrors
# ``_is_front_matter`` so ranking (not only the post-sort) knows about it.
_APPARATUS_SQL = (
    "("
    "lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%references%'"
    " OR lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%bibliography%'"
    " OR lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%appendix%'"
    " OR lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%supplement%'"
    " OR lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%frequently asked%'"
    " OR lower(coalesce(t.heading_path, '') || ' ' || coalesce(t.title, ''))"
    " LIKE '%trajector%'"
    " OR (length(coalesce(t.heading_num, '')) = 1"
    " AND t.heading_num GLOB '[A-Z]')"
    " OR t.heading_path GLOB '[A-Z] *'"
    " OR t.title GLOB '[A-Z] *'"
    ")"
)


async def _search_chunks(
    db: AsyncSession,
    query: str,
    top_k: int = 8,
    doc_ids: list[str] | None = None,
    scope_doc_ids: list[str] | None = None,
) -> list[dict]:
    # Queries can carry the same font/width damage as the documents
    # ("犌犅犜３８９２４" / "４．１"); normalize both sides to meet in the middle.
    query = normalize_encoding_artifacts(query)
    match = build_match(query)
    numbers = extract_section_numbers(query)
    if not match and not numbers:
        return []

    # Identifier channel: a query that names a document scopes every channel
    # to it instead of letting BM25 rank similar clauses from other
    # documents above the right one. An identifier with no matching
    # document yields no results rather than whole-library noise.
    routed_doc_ids = doc_ids
    identifier_routed = False
    if doc_ids is None:
        query_doc_ids = await doc_ids_from_query(db, query)
        if query_doc_ids is not None:
            routed_doc_ids = query_doc_ids or []
            identifier_routed = True

    # Collection narrowing happens AFTER identifier routing: routing needs
    # to run with doc_ids is None to resolve an identifier into documents,
    # and passing the collection as doc_ids would silently disable it.
    if scope_doc_ids is not None:
        allowed = set(scope_doc_ids)
        if not allowed:
            return []
        if routed_doc_ids is None:
            routed_doc_ids = sorted(allowed)
        else:
            routed_doc_ids = [doc_id for doc_id in routed_doc_ids if doc_id in allowed]
            if not routed_doc_ids:
                return []

    if identifier_routed and not routed_doc_ids:
        return []

    # Section-number queries go straight to the TOC node. This is what makes
    # "8.3" resolve to "8.3 方法" instead of BM25 noise such as 26.6.2.8.3.
    exact_hits = (
        await section_hits(db, numbers, doc_ids=routed_doc_ids, limit=top_k)
        if numbers
        else []
    )
    pure_section = is_pure_section_query(query)
    if exact_hits and pure_section:
        return exact_hits[:top_k]

    title_channel_hits = (
        await title_hits(
            db, query, doc_ids=routed_doc_ids, limit=max(1, top_k - len(exact_hits))
        )
        if not pure_section
        else []
    )

    merged: list[dict] = []
    seen_nodes: set[tuple[str, str | None]] = set()
    for hit in [*exact_hits, *title_channel_hits]:
        key = (hit["doc_id"], hit.get("node_id"))
        if key in seen_nodes:
            continue
        seen_nodes.add(key)
        merged.append(hit)

    remaining = max(0, top_k - len(merged))
    body_match = (
        _build_match(query, drop_identifiers=True)
        if identifier_routed and routed_doc_ids
        else match
    )
    bm25_hits = (
        # Over-fetch: apparatus hits (references / appendix / FAQ) are
        # demoted below body sections, so the body hit must already be in
        # the candidate pool rather than cut off by the raw BM25 rank.
        await _bm25_search(
            db, query, body_match, max(remaining * 3, remaining), routed_doc_ids
        )
        if body_match and remaining
        else []
    )

    seen_chunks = {
        chunk_id
        for hit in merged
        for chunk_id in hit.get("chunk_ids", [])
        if chunk_id is not None
    }
    seen_node_ids = {hit["node_id"] for hit in merged if hit.get("node_id")}
    for hit in bm25_hits:
        if hit["chunk_id"] in seen_chunks:
            continue
        if hit.get("node_id") and hit["node_id"] in seen_node_ids:
            continue
        merged.append(hit)

    merged = await _refine_generic_hits(
        db, query, merged, top_k, routed_doc_ids
    )

    # Reference/index/foreword pages are apparatus. Keep them, but put body
    # hits first unless the query itself asks for front matter.
    if not _FRONT_MATTER_RE.search(query):
        body_hits = [hit for hit in merged if not _is_front_matter(hit)]
        front_hits = [hit for hit in merged if _is_front_matter(hit)]
        merged = body_hits + front_hits

    # A query that repeats a section title names that section outright.
    # "4.2 薄膜介电性能…" is the section of the document that owns that
    # title, not the other document's unrelated "4.2"; an English heading
    # quoted inside a Chinese question points at that English section.
    # Promotion is stable, so channel order is otherwise preserved.
    echoed = [hit for hit in merged if title_echo(query, hit.get("title"))]
    if echoed:
        echoed_ids = {id(hit) for hit in echoed}
        merged = echoed + [hit for hit in merged if id(hit) not in echoed_ids]

    # The over-fetched BM25 tail exists so apparatus demotion has body
    # candidates to promote; the page itself keeps the top_k contract.
    merged = merged[:top_k]

    if not merged and identifier_routed and routed_doc_ids:
        return await _doc_fallback_hits(db, routed_doc_ids, top_k)
    if not merged and not identifier_routed and IDENT_RE.fullmatch(query.strip()):
        return await _like_search(db, query, top_k, routed_doc_ids)
    # Single-character CJK queries cannot match FTS: the character is a
    # subword inside a longer indexed token ("泵" lives inside the token
    # "水泵"), and FTS matches whole tokens, so the MATCH returns nothing.
    # Fall back to a substring LIKE so such searches still have recall (B7).
    # If the substring is absent too, fall through to the document channel:
    # a keyword added by curation may name the concept the body only spells
    # differently.
    if not merged and not identifier_routed and _is_short_cjk_query(query):
        like_hits = await _like_search(db, query, top_k, routed_doc_ids)
        if like_hits:
            return like_hits
    if not merged:
        # Document-level channel: a title or keyword set that contains every
        # query term is a real answer even when no chunk repeats them (the
        # body may be OCR-damaged, or the terms live in metadata). This is
        # also what lets ``set_keywords`` close the search-quality loop: the
        # keyword lands in doc_fts, so a query that missed before now returns
        # the document instead of an empty page.
        doc_hits = await search_doc_ids(db, query)
        if routed_doc_ids is not None:
            allowed = set(routed_doc_ids)
            doc_hits = [doc_id for doc_id in doc_hits if doc_id in allowed]
        if doc_hits:
            return await _doc_fallback_hits(db, doc_hits, top_k)
    return merged


def _is_short_cjk_query(query: str) -> bool:
    """True when the query is one or two CJK ideographs (a LIKE-only case)."""
    stripped = (query or "").strip()
    return (
        1 <= len(stripped) <= 2
        and all(_is_cjk(ch) for ch in stripped)
    )


async def _doc_fallback_hits(
    db: AsyncSession, doc_ids: list[str], limit: int
) -> list[dict]:
    """Doc-level hits when an identifier names documents but nothing more.

    An identifier routes to its document family, but after the identifier
    is dropped no body tokens remain for BM25 and no section number is
    given. Returning the documents themselves (title + first chunk) beats
    an empty results page; the web UI links them straight to the document.
    """
    docs = (
        (await db.execute(select(Document).where(Document.id.in_(doc_ids))))
        .scalars()
        .all()
    )
    hits: list[dict] = []
    for doc in docs[: max(1, limit)]:
        first = (
            await db.execute(
                select(Chunk)
                .where(Chunk.doc_id == doc.id)
                .order_by(Chunk.chunk_index)
                .limit(1)
            )
        ).scalar_one_or_none()
        snippet = (first.content if first else (doc.summary or "")).strip()[:240]
        page_start = first.page_start if first else None
        page_end = first.page_end if first else None
        hits.append(
            {
                "chunk_id": first.id if first else None,
                "chunk_ids": [first.id] if first else [],
                "doc_id": doc.id,
                "node_id": None,
                "heading_num": None,
                "heading_path": "",
                "title": doc.title,
                "page_start": page_start,
                "page_end": page_end,
                "chunk_page_start": page_start,
                "chunk_page_end": page_end,
                "snippet": snippet,
                "score": -50.0,
                "match_type": "doc",
            }
        )
    return hits


async def _refine_generic_hits(
    db: AsyncSession,
    query: str,
    hits: list[dict],
    top_k: int,
    doc_ids: list[str] | None,
) -> list[dict]:
    """Demote hits carried only by generic tokens.

    When every token that matched the top hits is a generic stand-by
    ("要求", "说明", …) and the query also had distinctive tokens, BM25
    ranked chunks that merely repeat the generic ones. Re-run the body
    match without the generic tokens; if that yields hits, put them first
    and demote the generic-only ones.
    """
    words = seg_query(query)
    distinctive = [
        word
        for word in _expand_synonyms(words)
        if word.lower() not in _GENERIC_TOKENS
    ]
    if not distinctive:
        return hits
    generic = [
        word
        for word in words
        if word.lower() in _GENERIC_TOKENS
    ]
    if not generic:
        return hits

    generic_set = {word.lower() for word in generic}

    def _matched_terms(hit: dict) -> set[str]:
        text = " ".join(
            (hit.get("snippet") or "", hit.get("heading_path") or "")
        ).lower()
        return {word.lower() for word in distinctive if word.lower() in text}

    bm25_hits = [hit for hit in hits if hit.get("match_type") == "bm25"]
    if not bm25_hits:
        return hits
    top_terms = _matched_terms(bm25_hits[0])
    if top_terms:
        # The top hit does match a distinctive term; nothing to fix.
        return hits

    refined_match = " OR ".join(_quote(word) for word in distinctive)
    refined = await _bm25_search(
        db, query, refined_match, top_k, doc_ids
    )
    if not refined:
        return hits

    for hit in refined:
        if hit["chunk_id"] in {
            existing.get("chunk_id") for existing in hits
        }:
            continue
        if hit.get("node_id") and hit.get("node_id") in {
            existing.get("node_id") for existing in hits
        }:
            continue
        hits.append(hit)

    # Generic-only bm25 hits sink below the refined ones.
    bm25_only = [hit for hit in hits if hit.get("match_type") == "bm25"]
    rest = [hit for hit in hits if hit.get("match_type") != "bm25"]
    bm25_only.sort(
        key=lambda hit: 0 if _matched_terms(hit) else 1
    )
    return rest + bm25_only[:top_k]
