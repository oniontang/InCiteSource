"""Search and usage feedback shared by Web and MCP."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..activity import usage
from ..index.collections import CollectionNotFound
from ..index.search import scoped_search
from ..models import Document

logger = logging.getLogger(__name__)


async def search_with_usage(
    db: AsyncSession,
    query: str,
    *,
    top_k: int,
    collection: str,
    tool: str,
    actor_agent: str | None,
    doc_ids: list[str] | None = None,
    filters: dict | None = None,
    mode: str = "auto",
    distinct_nodes: bool = True,
    fallback_to_library: bool = False,
    resolve_task: Callable[[], Awaitable[str | None]] | None = None,
    shared_session: bool = False,
) -> dict:
    """Log hits and misses. A console-owned session keeps its outer transaction."""
    options = dict(
        top_k=top_k, doc_ids=doc_ids, filters=filters, mode=mode,
        distinct_nodes=distinct_nodes,
    )
    try:
        payload = await scoped_search(db, query, collection=collection, **options)
    except CollectionNotFound as exc:
        if not fallback_to_library:
            raise
        payload = await scoped_search(db, query, collection="", **options)
        valid = "、".join(name for name, _count in exc.valid[:10]) or "（无）"
        payload["collection_note"] = (
            f"未找到分区「{collection}」，已改为全库检索；可用分区：{valid}"
        )

    async def log_usage() -> None:
        await usage.usage_log_write(
            db, query, tool, payload["results"], actor_agent=actor_agent,
            task_id=await resolve_task() if resolve_task else None,
        )

    try:
        if shared_session:
            async with db.begin_nested():
                await log_usage()
        else:
            await log_usage()
            await db.commit()
    except Exception:
        if not shared_session:
            await db.rollback()
        logger.warning("Could not record search usage for %s", tool, exc_info=True)
    return payload


async def hit_documents(db: AsyncSession, hits: list[dict]) -> dict[str, dict]:
    """Fetch just the titles and namespaces needed by the result page."""
    ids = {hit["doc_id"] for hit in hits}
    if not ids:
        return {}
    rows = await db.execute(
        select(Document.id, Document.title, Document.namespace_id)
        .where(Document.id.in_(ids))
    )
    return {row["id"]: dict(row) for row in rows.mappings()}
