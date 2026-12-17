from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.dependencies import app_session


router = APIRouter()


@router.get("/api/search")
async def api_search(
    request: Request,
    q: str = Query(min_length=1),
    top: int = Query(default=20, ge=1, le=100),
    collection: str = "",
) -> dict:
    from app.index.collections import CollectionNotFound
    from app.services.search import hit_documents, search_with_usage

    async with app_session(request) as session:
        try:
            payload = await search_with_usage(
                session, q, top_k=top, collection=collection,
                tool="web", actor_agent="human:web",
            )
        except CollectionNotFound as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        hits = payload["results"]
        docs = await hit_documents(session, hits)
    results = []
    for hit in hits:
        doc = docs.get(hit["doc_id"], {})
        is_doc_hit = hit.get("match_type") == "doc"
        results.append(
            {
                "docId": hit["doc_id"],
                "doc": doc.get("title", ""),
                "ns": doc.get("namespace_id", ""),
                "nodeId": hit.get("node_id"),
                "headingNum": hit.get("heading_num"),
                "path": "" if is_doc_hit else (hit.get("heading_path") or hit.get("title") or ""),
                "pageStart": None if is_doc_hit else hit.get("page_start"),
                "pageEnd": None if is_doc_hit else hit.get("page_end"),
                "score": float(hit.get("score") or 0.0),
                "chunkId": hit.get("chunk_id"),
                "snippet": hit.get("snippet") or "",
                "matchType": hit.get("match_type"),
                "collection": hit.get("collection"),
            }
        )
    return {
        "query": q,
        "results": results,
        "hint": payload["hint"],
        "scope": payload["scope"],
    }
