"""Job fingerprints, cooldowns, proposal records and stale job recovery."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CurationJob, CurationProposal, Document, new_uuid
from .policy import CURATOR_VERSION, COOLDOWN_DAYS


def _fingerprint(doc: Document, kind: str, params: dict) -> str:
    payload = json.dumps(
        {
            "updated_at": doc.updated_at,
            "content_hash": doc.content_hash,
            "curator_ver": CURATOR_VERSION,
            "kind": kind,
            "params": params,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _ensure_job(
    db: AsyncSession,
    doc: Document,
    kind: str,
    params: dict,
    priority: float,
    *,
    issue_id: str | None = None,
) -> CurationJob:
    fingerprint = _fingerprint(doc, kind, params)
    issue = issue_id or f"{doc.id}:{kind}"
    existing = (
        await db.execute(
            select(CurationJob).where(
                CurationJob.issue_id == issue, CurationJob.fingerprint == fingerprint
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    job = CurationJob(
        id=new_uuid(),
        issue_id=issue,
        doc_id=doc.id,
        kind=kind,
        fingerprint=fingerprint,
        priority=priority,
    )
    db.add(job)
    await db.flush()
    return job


async def _recently_done(
    db: AsyncSession, doc_id: str, kind: str, *, days: int = COOLDOWN_DAYS
) -> bool:
    """Cooldown: this kind was already settled within ``days``.

    Settled means applied, skipped, rejected or rolled back — a skip is a
    decision too, and the fingerprint moves whenever a sibling job writes the
    document, so without this every summary fix would re-open the other
    kinds. A human restore also lands here, which is what stops the
    "restore → curator changes it again" loop.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    row = (
        await db.execute(
            select(CurationJob.id).where(
                CurationJob.doc_id == doc_id,
                CurationJob.kind == kind,
                CurationJob.status.in_(("applied", "skipped", "rejected", "rolled_back")),
                CurationJob.updated_at >= cutoff,
            ).limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def _record_proposal(
    db: AsyncSession,
    job: CurationJob,
    strategy: str,
    ops: list[dict],
    outcome: dict,
    run_id: str,
    rationale: str,
    *,
    proposal_id: str | None = None,
) -> CurationProposal:
    verdict = "accepted"
    if outcome["dropped_ops"] and not outcome["applied_ops"]:
        verdict = "rejected"
    elif outcome["dropped_ops"] or outcome["pending_ops"]:
        verdict = "partial"
    proposal = CurationProposal(
        id=proposal_id or new_uuid(),
        job_id=job.id,
        strategy=strategy,
        run_id=run_id,
        rationale=rationale,
        payload_json=json.dumps({"ops": ops}, ensure_ascii=False),
        results_json=json.dumps(outcome["results"], ensure_ascii=False),
        verdict=verdict,
        applied_ops=outcome["applied_ops"],
        dropped_ops=outcome["dropped_ops"],
    )
    db.add(proposal)
    await db.flush()
    return proposal


async def recover_stale_jobs(db: AsyncSession) -> int:
    """Requeue jobs whose worker died mid-run (ADR-0002 §9.4).

    ``updated_at`` is written by ``utcnow_iso()`` (ISO-8601 with a ``T``
    separator), but SQLite's ``datetime('now', ...)`` emits a space
    separator. Comparing the two as strings is silently wrong — ``'T'`` sorts
    after ``' '``, so every stored timestamp reads as *newer* than the cutoff
    and no job is ever recovered. Build the cutoff in the same format instead.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    result = await db.execute(
        text(
            "UPDATE curation_jobs SET status='queued', last_error='stale heartbeat' "
            "WHERE status='running' AND updated_at < :cutoff"
        ),
        {"cutoff": cutoff},
    )
    await db.commit()
    return result.rowcount or 0
