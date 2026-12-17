"""Human review operations. A change and its audit records commit together."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..curation import baselines
from ..curation.dispatch import Dispatcher
from ..curation.issues import invalidate_stats_cache
from ..curation.outcomes import mark_regressed, record_outcome
from ..curation.undo import undo_proposal
from ..db import session_factory
from ..models import CurationJob, CurationProposal, Document


async def list_baselines(engine: AsyncEngine, doc_id: str) -> dict:
    async with session_factory(engine)() as session:
        doc = await session.get(Document, doc_id)
        if doc is None:
            raise LookupError("document not found")
        rows = await session.scalars(
            select(baselines.DocBaseline)
            .where(baselines.DocBaseline.doc_id == doc_id)
            .order_by(baselines.DocBaseline.id.desc())
        )
        items = [await baselines.baseline_out(session, row, doc) for row in rows]
    return {"doc_id": doc_id, "baselines": items}


async def restore_baseline(
    engine: AsyncEngine, doc_id: str, baseline_id: int | None, *, force: bool, actor: str
) -> dict:
    async with session_factory(engine).begin() as session:
        result = await baselines.restore_baseline(session, doc_id, baseline_id, force=force)
        await record_outcome(
            session,
            doc_id=doc_id,
            action="restored_forced" if result.get("forced") else "restored_by_human",
            actor=actor,
            strategy="baseline_restore",
            note=f"baseline {result.get('baseline_id')}",
        )
        await mark_regressed(session, doc_id, None)
    invalidate_stats_cache()
    return result


async def list_proposals(
    engine: AsyncEngine, *, doc_id: str | None, verdict: str | None, limit: int
) -> dict:
    stmt = (
        select(CurationProposal, CurationJob.doc_id, CurationJob.kind)
        .outerjoin(CurationJob, CurationJob.id == CurationProposal.job_id)
        .order_by(CurationProposal.created_at.desc())
    )
    if verdict:
        stmt = stmt.where(CurationProposal.verdict == verdict)
    if doc_id:
        stmt = stmt.where(CurationJob.doc_id == doc_id)
    async with session_factory(engine)() as session:
        rows = await session.execute(stmt.limit(limit))
        payload = [
            {
                "id": row.id,
                "jobId": row.job_id,
                "docId": document_id,
                "kind": kind,
                "strategy": row.strategy,
                "verdict": row.verdict,
                "rationale": row.rationale,
                "ops": json.loads(row.payload_json or "{}").get("ops", []),
                "results": json.loads(row.results_json or "[]"),
                "appliedOps": row.applied_ops,
                "droppedOps": row.dropped_ops,
                "createdAt": row.created_at,
            }
            for row, document_id, kind in rows
        ]
    return {"proposals": payload, "count": len(payload)}


async def _proposal(session: AsyncSession, proposal_id: str) -> CurationProposal:
    proposal = await session.get(CurationProposal, proposal_id)
    if proposal is None:
        raise LookupError("proposal not found")
    return proposal


async def approve(engine: AsyncEngine, data_dir: Path, proposal_id: str) -> dict:
    async with session_factory(engine).begin() as session:
        proposal = await _proposal(session, proposal_id)
        job = await session.get(CurationJob, proposal.job_id)
        if job is None:
            raise LookupError("job not found")
        dispatcher = Dispatcher(
            session, data_dir, job.doc_id, job_id=job.id, allow_approval=True,
        )
        try:
            result = await dispatcher.apply_proposal(proposal_id)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        if job.status == "proposed":
            job.status = "applied" if result.get("applied") else "rejected"
    invalidate_stats_cache()
    return result


async def reject(engine: AsyncEngine, proposal_id: str, *, actor: str) -> dict:
    async with session_factory(engine).begin() as session:
        proposal = await _proposal(session, proposal_id)
        proposal.verdict = "rejected"
        job = await session.get(CurationJob, proposal.job_id)
        if job is not None:
            job.status = "rejected"
            await record_outcome(
                session, doc_id=job.doc_id, issue_id=job.issue_id, kind=job.kind,
                strategy=proposal.strategy, action="rejected", actor=actor,
                note=f"proposal {proposal_id}",
            )
    return {"proposal_id": proposal_id, "verdict": "rejected"}


async def undo(engine: AsyncEngine, data_dir: Path, proposal_id: str) -> dict:
    async with session_factory(engine).begin() as session:
        result = await undo_proposal(session, data_dir, proposal_id)
    invalidate_stats_cache()
    return result
