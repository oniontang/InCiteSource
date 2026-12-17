"""Write run handoffs and reusable lessons."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentNote


async def _write_handoff(db: AsyncSession, summary: dict) -> None:
    """Leave one readable note per run (§9.1 step 5).

    Jobs and outcomes are machine records; an agent picking up tomorrow reads
    the hand-off notes first, so a run that changed nothing must say so too.
    """
    changed = [
        f"{doc['title'][:40]} ({sum(job.get('applied', 0) for job in doc['jobs'])} 项)"
        for doc in summary["documents"]
        if any(job.get("applied") for job in doc["jobs"])
    ]
    if changed:
        body = (
            f"curator {summary['run_id']}：改了 {len(changed)} 份文档、"
            f"{summary['applied']} 项。\n" + "\n".join(f"- {line}" for line in changed)
        )
    else:
        body = (
            f"curator {summary['run_id']}：本轮没有需要改动的内容"
            f"（跳过 {summary['skipped']} 项）。"
        )
    if summary.get("timed_out"):
        body += "\n注意：达到墙钟预算提前结束，剩余文档留待下一轮。"
    search_jobs = summary.get("search_jobs") or []
    if search_jobs:
        pending = sum(1 for job in search_jobs if job.get("pending"))
        body += (
            f"\n零命中查询：本轮处理 {len(search_jobs)} 个候选 job，"
            f"{pending} 个待批提案。"
        )
    try:
        db.add(AgentNote(author="curator", kind="handoff", body=body))
        await db.commit()
    except Exception:  # a missing table must not fail the run
        await db.rollback()


async def _write_lessons(db: AsyncSession, summary: dict) -> int:
    """Turn this run's outcomes into durable lessons (§11.3).

    A lesson is only worth writing when the run actually observed something
    generalizable — not per document. Three patterns qualify:

    - a strategy helped: write down which kind it fixed and how much;
    - a strategy made things worse: write down that it should not be used;
    - a kind was attempted and found nothing to do on every document:
      record that the issue detector is over-firing for this corpus.

    ``lesson_write`` consolidates: re-observing the same lesson bumps its
    support count instead of adding a row, so a lesson that keeps recurring
    rises in ``lesson_search`` results.
    """
    from app.activity.lessons import lesson_write

    written = 0
    per_kind: dict[str, dict] = {}
    for doc in summary["documents"]:
        for job in doc["jobs"]:
            kind = job.get("kind")
            if not kind:
                continue
            bucket = per_kind.setdefault(
                kind, {"applied": 0, "nothing": 0, "docs": 0, "delta": 0}
            )
            bucket["docs"] += 1
            bucket["applied"] += int(job.get("applied") or 0)
            if job.get("skipped") == "nothing to do":
                bucket["nothing"] += 1
            if job.get("shortChunks"):
                bucket["delta"] += int(job["shortChunks"])

    for kind, bucket in per_kind.items():
        if bucket["applied"]:
            strategy = _RULE_STRATEGY.get(kind, "rule")
            written += await _safe_lesson(
                lesson_write,
                db,
                trigger=f"{kind} 文档的确定性修复",
                issue=(
                    f"{bucket['docs']} 份文档存在 {kind} 问题，"
                    f"其中 {bucket['applied']} 项可由确定性规则修复"
                ),
                solution=f"{strategy} 能处理；短切片数减少 {abs(bucket['delta'])}",
                keywords=f"{kind},{strategy}",
                author_agent="curator",
            )
        elif bucket["docs"] and bucket["nothing"] == bucket["docs"]:
            written += await _safe_lesson(
                lesson_write,
                db,
                trigger=f"{kind} 告警反复出现但无可修项",
                issue=(
                    f"本轮 {bucket['docs']} 份文档的 {kind} 检查全部没有可修项，"
                    "说明检测口径与语料不匹配"
                ),
                solution="不要重复派发该 job；先检查检测规则是否需要放宽或收窄",
                keywords=f"{kind},detector",
                author_agent="curator",
            )
    return written


_RULE_STRATEGY = {
    "short-chunks": "rule_merge",
    "missing-pages": "rule_page_ranges",
}


async def _safe_lesson(lesson_write, db: AsyncSession, **kwargs) -> int:
    """A lesson write must never fail the run."""
    try:
        await lesson_write(db, **kwargs)
        await db.commit()
        return 1
    except Exception:
        await db.rollback()
        return 0
