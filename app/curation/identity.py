"""Migrate node aliases and rewrite activity references in one transaction."""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import NodeIdAlias
from ..node_identity import assign_anchored_ids, remap_ids, resolve_node_id


async def record_aliases(
    db: AsyncSession, doc_id: str, mapping: dict[str, str], reason: str = "anchored"
) -> int:
    """Write old→new rows, ignoring pairs already recorded."""
    if not mapping:
        return 0
    existing = set(
        (
            await db.execute(
                select(NodeIdAlias.old_id).where(NodeIdAlias.doc_id == doc_id)
            )
        ).scalars()
    )
    written = 0
    for old_id, new_id in mapping.items():
        if old_id in existing or old_id == new_id:
            continue
        db.add(
            NodeIdAlias(
                doc_id=doc_id, old_id=old_id, new_id=new_id, reason=reason
            )
        )
        written += 1
    return written


async def rewrite_references(db: AsyncSession, doc_id: str, mapping: dict[str, str]) -> dict:
    """Point activity-layer rows at the anchored ids.

    Every table that stores ``node_id`` is updated in place. ``chunks`` and
    ``toc_nodes`` are rebuilt by the caller; this only touches rows that
    survive a reindex.
    """
    if not mapping:
        return {}
    counts: dict[str, int] = {}
    for table in ("agent_notes", "activities", "errata", "usage_log", "resources"):
        for old_id, new_id in mapping.items():
            result = await db.execute(
                text(
                    f"UPDATE {table} SET node_id = :new WHERE doc_id = :doc AND node_id = :old"
                ),
                {"new": new_id, "doc": doc_id, "old": old_id},
            )
            if result.rowcount:
                counts[table] = counts.get(table, 0) + result.rowcount
    return counts
