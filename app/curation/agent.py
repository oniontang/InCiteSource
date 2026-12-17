"""Build curator context and run the model with validated tools."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentNote, CurationJob, Document, utcnow_iso
from .dispatch import Dispatcher
from .outcomes import record_outcome
from .rules import run_rule_strategies


async def _prior_context(db: AsyncSession, doc: Document, kind: str) -> str:
    """What previous agents learned about this document / issue kind.

    Two sources, both previously invisible to the curator: hand-off and
    pitfall notes anchored to the document, and lessons matching its title
    or the issue kind. They go into the agent's user turn so a run starts
    from the last agent's conclusion instead of rediscovering it.
    """
    from app.activity.lessons import lesson_search
    from app.activity.notes import notes_list

    lines: list[str] = []
    try:
        notes = await notes_list(db, doc_id=doc.id, limit=10)
    except Exception:  # a partial database must not kill the run
        notes = []
    for note in notes:
        if note.kind not in ("handoff", "pitfall"):
            continue
        body = " ".join((note.body or "").split())[:300]
        lines.append(f"- [{note.kind}] {note.author}: {body}")
    for lesson in await lesson_search(db, f"{doc.title} {kind}", top_k=3):
        lines.append(
            f"- [lesson ×{lesson.support_count or 1}] {lesson.trigger}: "
            f"{lesson.issue} → {lesson.solution}"
        )
    return "\n".join(lines)


async def run_agent(
    db: AsyncSession,
    doc: Document,
    data_dir,
    job: CurationJob,
    run_id: str,
    *,
    max_calls: int | None = None,
    runtime: tuple | None = None,
    verify: bool = True,
    extra_context: str = "",
    defer_low_risk: bool = False,
) -> dict:
    """The agent loop (P2). Falls back to rules when no LLM is configured.

    The endpoint and tuning are resolved through ``llm.purpose``: 编修's
    bound endpoint first, then the DB default, then ``.env`` — the same
    chain ingest uses. ``runtime`` lets ``run_once`` resolve once per run
    instead of once per document. ``max_calls`` also comes from the 编修
    settings unless a caller forces it. ``verify`` rides through to the
    dispatcher so every applied op is measured (self-evolution L2).
    ``extra_context`` carries a job-specific task (the missed query for
    ``zero-result-queries``); ``defer_low_risk`` makes a new strategy's
    writes proposal-only until a human approves them (§5.6).
    """
    from ..llm.purpose import resolve_runtime

    if runtime is None:
        runtime = await resolve_runtime(db, "bianxiu")
    settings, endpoint, cfg = runtime
    if settings is None:
        return await run_rule_strategies(
            db, doc, data_dir, job, run_id, verify=verify
        )

    from ..llm.agent import run_tool_loop

    dispatcher = Dispatcher(
        db, data_dir, doc.id, job_id=job.id, run_id=run_id, verify=verify,
        defer_low_risk=defer_low_risk,
    )
    prior = await _prior_context(db, doc, job.kind)
    context = "\n\n".join(part for part in (prior, extra_context) if part)
    result = await run_tool_loop(
        dispatcher,
        doc,
        max_calls=int(max_calls if max_calls is not None else cfg.get("max_calls", 20)),
        run_id=run_id,
        settings=settings,
        context=context,
        system_prompt=(cfg.get("prompts") or {}).get("system_prompt"),
    )
    result["endpoint"] = endpoint
    if (
        result.get("error")
        and not result.get("applied", 0)
        and not result.get("pending", 0)
    ):
        # The endpoint is configured but the call failed. With nothing yet
        # written, the deterministic path is still safe and better than a
        # maintenance pass that silently does nothing.
        fallback = await run_rule_strategies(
            db, doc, data_dir, job, run_id, verify=verify
        )
        fallback["agent_error"] = result["error"]
        return fallback
    if result.get("applied", 0) or result.get("pending", 0):
        job.status = "applied" if result.get("applied", 0) else "proposed"
        await record_outcome(
            db,
            doc_id=doc.id,
            issue_id=job.issue_id,
            kind=job.kind,
            strategy="agent",
            action="applied" if result.get("applied", 0) else "partial",
            actor="curator",
            note=f"agent steps={result.get('steps')}",
        )
    else:
        job.status = "skipped"
        if result.get("error"):
            job.last_error = result["error"]
    # The agent's closing summary (why it acted / why it declined) is part of
    # the audit trail even when it proposed nothing — that "why not" is the
    # answer to "was the model conservative for a reason?" Flushed in the
    # caller's transaction; a note must never fail the run itself.
    summary = (result.get("summary") or "").strip()
    if summary:
        try:
            async with db.begin_nested():
                db.add(
                    AgentNote(
                        author="curator",
                        kind="handoff",
                        doc_id=doc.id,
                        body=f"curator {run_id}：{summary[:800]}",
                    )
                )
                await db.flush()
        except Exception:
            logging.getLogger(__name__).exception("Could not save curator handoff")
    job.updated_at = utcnow_iso()
    await db.flush()
    return {"job_id": job.id, "kind": job.kind, **result}
