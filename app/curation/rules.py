"""Execute and verify deterministic fixes within the job transaction."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CurationJob, Document, new_uuid, utcnow_iso
from . import strategies
from .ops import apply_ops, build_context
from .outcomes import record_outcome
from .jobs import _record_proposal


async def run_rule_strategies(
    db: AsyncSession,
    doc: Document,
    data_dir,
    job: CurationJob,
    run_id: str,
    *,
    max_chunk_chars: int = 1200,
    verify: bool = True,
) -> dict:
    """The no-LLM path for one job: plan, validate, apply, record.

    The strategy used is the first *applicable* one in the outcome ranking
    (§11.1): the cheap deterministic pass until the ledger has enough
    evidence to say a different strategy works better for this issue kind.
    """
    from .outcomes import rank_strategies, strategies_for

    ctx = await build_context(db, doc, data_dir)
    nodes = await ctx.nodes()
    chunks = await ctx.chunks()
    node_map = {node.node_id: node for node in nodes}

    suppressed = await _suppressing_lesson(db, job.kind)
    if suppressed is not None:
        # A lesson from previous runs says this detector keeps firing with
        # nothing to fix. Skipping is a decision the run records, not a bug.
        job.status = "skipped"
        job.last_error = f"suppressed by lesson {suppressed.id}"
        job.updated_at = utcnow_iso()
        await db.flush()
        return {
            "job_id": job.id,
            "kind": job.kind,
            "ops": 0,
            "skipped": f"lesson: {suppressed.trigger}",
            "lesson_id": suppressed.id,
        }

    ranked = strategies_for(job.kind, await rank_strategies(db, job.kind))
    if not ranked:
        return {"job_id": job.id, "kind": job.kind, "skipped": "no rule strategy"}
    # The agent strategies are only reachable through run_agent; here the
    # rule strategies are what can actually run, so take the first of those.
    strategy = next(
        (name for name in ranked if name.startswith("rule_")),
        ranked[0],
    )

    if strategy == "rule_merge" and job.kind == "short-chunks":
        ops = strategies.plan_short_chunk_merges(chunks, node_map, max_chunk_chars)
    elif strategy == "rule_page_ranges" and job.kind == "missing-pages":
        ops = strategies.plan_page_range_fixes(nodes)
    else:
        return {"job_id": job.id, "kind": job.kind, "skipped": "no rule strategy"}

    if not ops:
        job.status = "skipped"
        job.updated_at = utcnow_iso()
        return {"job_id": job.id, "kind": job.kind, "ops": 0, "skipped": "nothing to do"}

    # The proposal id is minted here, not in _record_proposal: the pre-write
    # snapshot must name the same proposal the undo path will look up. The
    # old ordering passed the job id to apply_ops, so a snapshot existed but
    # could never be found by proposal id.
    proposal_id = new_uuid()
    outcome = await apply_ops(ctx, ops, proposal_id, verify=verify)
    proposal = await _record_proposal(
        db,
        job,
        strategy,
        ops,
        outcome,
        run_id,
        rationale=f"deterministic: {job.kind}",
        proposal_id=proposal_id,
    )

    verification = outcome.get("verify")
    if verification and verification.get("verdict") == "worse":
        # Closed-loop verification (self-evolution L2): the write measured
        # worse than the pre-write state and has already been rolled back
        # by apply_ops. Record it, leave a negative lesson, do not retry.
        from .verify import record_auto_rollback

        await record_auto_rollback(
            db,
            doc_id=doc.id,
            issue_id=job.issue_id,
            kind=job.kind,
            strategy=strategy,
            verify=verification,
            proposal_id=proposal.id,
        )
        job.status = "skipped"
        job.last_error = "auto rollback: " + "; ".join(verification.get("reasons") or [])
        job.updated_at = utcnow_iso()
        await db.flush()
        return {
            "job_id": job.id,
            "kind": job.kind,
            "strategy": strategy,
            "proposal_id": proposal.id,
            "applied": 0,
            "auto_rolled_back": True,
            "verify": verification,
        }

    if outcome["applied_ops"]:
        job.status = "applied"
        delta = _delta_for(job.kind, chunks, await ctx.chunks())
        verdict = _verdict_for(verification, delta)
        await record_outcome(
            db,
            doc_id=doc.id,
            issue_id=job.issue_id,
            kind=job.kind,
            strategy=strategy,
            action="applied" if not outcome["dropped_ops"] else "partial",
            verdict=verdict,
            actor="curator",
            delta=delta or None,
            verify=verification,
            note=f"proposal {proposal.id}",
        )
    elif outcome["pending_ops"]:
        job.status = "proposed"
    else:
        job.status = "rejected"
    job.updated_at = utcnow_iso()
    await db.flush()
    result = {
        "job_id": job.id,
        "kind": job.kind,
        "strategy": strategy,
        "proposal_id": proposal.id,
        "applied": outcome["applied_ops"],
        "pending": outcome["pending_ops"],
        "dropped": outcome["dropped_ops"],
    }
    if outcome["applied_ops"]:
        # Carry the measured delta up so the run summary (and the lessons
        # derived from it) can say "short slices dropped by N".
        result.update(_delta_for(job.kind, chunks, await ctx.chunks()))
    return result


def _delta_for(kind: str, before, after) -> dict:
    if kind == "short-chunks":
        short_before = sum(1 for chunk in before if len(chunk.content or "") < strategies.SHORT_CHUNK_CHARS)
        short_after = sum(1 for chunk in after if len(chunk.content or "") < strategies.SHORT_CHUNK_CHARS)
        return {"shortChunks": short_after - short_before}
    if kind == "missing-pages":
        return {"nodes": len(after) - len(before)}
    return {}


def _verdict_for(verification: dict | None, delta: dict) -> str:
    """Verdict for the outcome row: verifier verdict when available.

    Falls back to the legacy delta heuristic for unmeasured writes
    (``--no-verify``), keeping history comparable.
    """
    if verification:
        return verification.get("verdict") or "neutral"
    if any(value < 0 for value in delta.values()):
        return "better"
    if any(value > 0 for value in delta.values()):
        return "worse"
    return "neutral"


async def _suppressing_lesson(db: AsyncSession, kind: str):
    """A recent lesson saying this detector over-fires with nothing to fix.

    ``_write_lessons`` records "all documents had nothing to do" with the
    ``detector`` keyword. Three observations (every run refreshes the
    ``updated_at``) mean dispatching this kind again is busy-work until the
    corpus or detector changes; the 14-day window lets it recover on its own.
    """
    from app.activity.models import Lesson

    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=14)
    ).isoformat()
    rows = (
        (
            await db.execute(
                select(Lesson).where(Lesson.keywords.like(f"%{kind}%"))
            )
        )
        .scalars()
        .all()
    )
    for lesson in rows:
        if "detector" not in (lesson.keywords or ""):
            continue
        if (lesson.support_count or 1) < 3:
            continue
        if (lesson.updated_at or "") < cutoff:
            continue
        return lesson
    return None
