"""Score and select documents for a curator run."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Document
from . import strategies
from .policy import DEFAULT_DOC_LIMIT


def score_doc(
    doc: Document,
    alerts: list[dict],
    heat: float,
    now: datetime,
    feedback: float = 0.0,
) -> float:
    """ADR-0002 §9.2: alerts, usage heat, staleness, fingerprint change.

    ``feedback`` counts what other agents left on the document — pitfall /
    hand-off notes and confirmed errata. A document an agent complained
    about deserves a look even when no deterministic alert fires.
    """
    count = sum(alert["count"] for alert in alerts)
    stale = 0.0
    try:
        updated = datetime.fromisoformat(doc.updated_at)
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if updated < now - timedelta(days=30):
            stale = 1.0
    except (TypeError, ValueError):
        stale = 0.0
    return 3.0 * count + 2.0 * heat + 1.0 * stale + 2.0 * feedback


def _usage_heat(rows: list[tuple]) -> float:
    """ADR-0002 §11.2: searched often but never marked used → high heat."""
    if not rows:
        return 0.0
    total = 0.0
    for used, created_at in rows:
        weight = 3.0 if used else 1.0
        try:
            when = datetime.fromisoformat(created_at)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            age = max(0.0, (datetime.now(timezone.utc) - when).total_seconds() / 86400)
        except (TypeError, ValueError):
            age = 0.0
        total += weight / (1.0 + age)
    return total


async def _has_table(db: AsyncSession, name: str) -> bool:
    from sqlalchemy import text as sql_text

    row = (
        await db.execute(
            sql_text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"),
            {"name": name},
        )
    ).scalar_one_or_none()
    return row is not None


async def select_documents(db: AsyncSession, data_dir, limit: int = DEFAULT_DOC_LIMIT) -> list[Document]:
    """Top-scored ready documents, most urgent first (ADR-0002 §9.2).

    ``_quality_groups`` covers unplaced / missing pages / duplicates /
    failures, but not short slices — a document whose only problem is short
    slices would score zero and never be picked. Short-slice counts are
    added here so the deterministic strategies can actually reach them.
    """
    from . import issues as issues_mod
    from sqlalchemy import text as sql_text

    path = Path((await db.execute(sql_text("PRAGMA database_list"))).first()[2])
    groups = issues_mod.quality_groups(path, data_dir)
    by_doc: dict[str, list[dict]] = {}
    for group in groups:
        by_doc.setdefault(group["docId"], []).append(group)

    short_rows = (
        await db.execute(
            sql_text(
                "SELECT doc_id, COUNT(*) FROM chunks "
                "WHERE length(content) < :threshold GROUP BY doc_id"
            ),
            {"threshold": strategies.SHORT_CHUNK_CHARS},
        )
    ).all()
    for doc_id, count in short_rows:
        by_doc.setdefault(doc_id, []).append(
            {"id": f"{doc_id}:short-chunks", "kind": "short-chunks",
             "count": int(count), "docId": doc_id}
        )

    usage_rows = (
        await db.execute(sql_text("SELECT doc_id, used, created_at FROM usage_log"))
    ).all() if await _has_table(db, "usage_log") else []
    usage_by_doc: dict[str, list[tuple]] = {}
    for doc_id, used, created_at in usage_rows:
        usage_by_doc.setdefault(doc_id, []).append((used, created_at))

    # What other agents said about each document. Notes and confirmed errata
    # used to feed only ``has_usage_feedback`` (correct_text); they are a
    # general "a human/agent thinks this document is wrong" signal and
    # belong in the priority score too.
    feedback_by_doc: dict[str, int] = {}
    if await _has_table(db, "agent_notes"):
        for doc_id, count in (
            await db.execute(
                sql_text(
                    "SELECT doc_id, COUNT(*) FROM agent_notes "
                    "WHERE doc_id IS NOT NULL AND kind IN ('pitfall', 'handoff') "
                    "GROUP BY doc_id"
                )
            )
        ).all():
            feedback_by_doc[doc_id] = feedback_by_doc.get(doc_id, 0) + int(count)
    if await _has_table(db, "errata"):
        for doc_id, count in (
            await db.execute(
                sql_text(
                    "SELECT doc_id, COUNT(*) FROM errata "
                    "WHERE status = 'confirmed' GROUP BY doc_id"
                )
            )
        ).all():
            feedback_by_doc[doc_id] = feedback_by_doc.get(doc_id, 0) + int(count)

    now = datetime.now(timezone.utc)
    docs = (
        (await db.execute(select(Document).where(Document.status == "ready")))
        .scalars()
        .all()
    )
    scored = [
        (
            score_doc(
                doc,
                by_doc.get(doc.id, []),
                _usage_heat(usage_by_doc.get(doc.id, [])),
                now,
                feedback=min(feedback_by_doc.get(doc.id, 0), 5),
            ),
            doc,
        )
        for doc in docs
    ]
    scored.sort(key=lambda item: (-item[0], item[1].updated_at))
    return [doc for score, doc in scored if score > 0][:limit]
