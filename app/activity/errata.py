"""Propose and review corrections and attach confirmed ones to hits."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Chunk, TocNode, utcnow_iso
from .models import Erratum, Activity


# Erratum lifecycle: proposed by default (never affects retrieval);
# a review that endorses it promotes it to confirmed (retrieval returns
# the erratum alongside the content); a rejecting review sets rejected.
ERRATUM_STATUSES = ("proposed", "confirmed", "rejected")

# Erratum scopes, per document dialect:
#   error      — a mistake in the text
#   superseded — legal: replaced/repealed by another document or clause
#   retracted  — academic: withdrawn, must not be cited without notice
ERRATUM_SCOPES = ("error", "superseded", "retracted")


async def erratum_upsert(
    db: AsyncSession,
    doc_id: str,
    node_id: str | None,
    body: str,
    proposed_by: str,
    chunk_id: int | None = None,
    activity_id: int | None = None,
    scope: str = "error",
    supersedes_doc_id: str | None = None,
    supersedes_node_id: str | None = None,
) -> Erratum:
    """Create an erratum row when an agent writes kind='erratum'.

    scope="superseded" / "retracted" require a body explaining the
    replacement / retraction source; supersedes_* may name the replacing
    document or clause for superseded items.
    """
    if scope not in ERRATUM_SCOPES:
        raise ValueError(f"invalid scope: {scope}")
    if scope == "superseded" and not supersedes_doc_id and not supersedes_node_id:
        raise ValueError(
            "superseded erratum must name the replacement via "
            "supersedes_doc_id (or supersedes_node_id); explain it in the body"
        )
    erratum = Erratum(
        doc_id=doc_id,
        node_id=node_id,
        chunk_id=chunk_id,
        body=body,
        scope=scope,
        supersedes_doc_id=supersedes_doc_id,
        supersedes_node_id=supersedes_node_id,
        proposed_by=proposed_by,
        activity_id=activity_id,
    )
    db.add(erratum)
    await db.flush()
    return erratum


async def confirm_erratum(
    db: AsyncSession,
    activity_id: int,
    confirmed_by: str,
    accepted: bool,
    *,
    reviewer_session: str | None = None,
) -> Erratum | None:
    """Promote/demote the erratum referenced by a 'review' activity.

    A second agent independently verified: accepted=True -> confirmed
    (retrieval will surface the correction), False -> rejected.

    Two-party gate enforced in code: the reviewer must differ from the
    proposer, otherwise one compromised/buggy agent can confirm its own
    fabricated correction and inject it into everyone's retrieval. The gate
    keys on the server-assigned ``session_id`` when both sides carry one,
    because the self-reported ``actor_agent`` name is trivially spoofable
    (an agent can declare a different name and approve its own erratum). It
    falls back to comparing names only for legacy rows with no session.
    """
    from sqlalchemy import select as _select

    review = await db.get(Activity, activity_id)
    if review is None or review.kind != "review" or review.reply_to is None:
        return None
    original = await db.get(Activity, review.reply_to)
    if original is None or original.kind != "erratum":
        return None

    # Prefer the unforgeable session identity over the self-reported name.
    proposer_session = original.session_id
    effective_reviewer_session = reviewer_session or review.session_id
    if proposer_session and effective_reviewer_session:
        if proposer_session == effective_reviewer_session:
            raise ValueError(
                "self-confirmation forbidden: the reviewer's session matches "
                "the erratum proposer's session"
            )
    elif confirmed_by == original.actor_agent:
        raise ValueError(
            "self-confirmation forbidden: the reviewer must differ from "
            f"the erratum proposer ({original.actor_agent})"
        )
    if confirmed_by and review.actor_agent and confirmed_by != review.actor_agent:
        raise ValueError(
            "confirmed_by must match the review activity's author: "
            f"review was written by {review.actor_agent}"
        )

    stmt = _select(Erratum).where(Erratum.activity_id == original.id)
    erratum = (await db.execute(stmt)).scalars().first()
    if erratum is None:
        # erratum written before the errata table existed; create from log
        erratum = Erratum(
            doc_id=original.doc_id or "",
            node_id=original.node_id,
            chunk_id=original.chunk_id,
            body=original.content or "",
            proposed_by=original.actor_agent,
            activity_id=original.id,
        )
        db.add(erratum)
        await db.flush()

    if erratum.status in ("confirmed", "rejected"):
        # Frozen once decided: a later review must not flip the verdict.
        # Re-litigating requires a NEW erratum against the same content.
        raise ValueError(
            f"erratum already {erratum.status} "
            f"(by {erratum.confirmed_by}); write a new erratum to re-open"
        )

    erratum.status = "confirmed" if accepted else "rejected"
    erratum.confirmed_by = confirmed_by
    erratum.updated_at = utcnow_iso()
    await db.flush()
    return erratum


async def errata_for_chunks(
    db: AsyncSession,
    doc_id: str,
    chunk_ids: list[int],
    node_ids: list[str] | None = None,
) -> list[Erratum]:
    """Confirmed errata attached to the given chunks/nodes (retrieval QA).

    OR semantics: an erratum anchored by node_id only still matches a hit
    whose chunk_ids intersect — most errata carry no chunk_id. An erratum
    anchored to an ancestor node (a whole chapter) matches every hit in
    its subtree, because the correction covers the chapter's content.
    """
    stmt = select(Erratum).where(
        Erratum.doc_id == doc_id,
        Erratum.status == "confirmed",
    )
    errata = list((await db.execute(stmt)).scalars().all())

    if not errata or (not chunk_ids and not node_ids):
        return []

    hit_node_ids: set[str] = set(node_ids or [])
    if chunk_ids:
        rows = await db.execute(
            select(Chunk.node_id).where(
                Chunk.doc_id == doc_id, Chunk.id.in_(chunk_ids)
            )
        )
        hit_node_ids |= {n for n in rows.scalars() if n}

    # node_ids are flat sequence numbers ("doc:0157"), hierarchy lives in
    # toc_nodes.parent_id — compute each hit's ancestor chain so an
    # erratum anchored to a chapter root covers all of its subsections.
    ancestors: set[str] = set()
    if hit_node_ids:
        rows = await db.execute(
            select(TocNode.node_id, TocNode.parent_id).where(
                TocNode.doc_id == doc_id
            )
        )
        parent_of = {n: p for n, p in rows.all()}
        for node_id in hit_node_ids:
            current, seen = node_id, set()
            while current and current not in seen:
                seen.add(current)
                parent = parent_of.get(current)
                if parent:
                    ancestors.add(parent)
                current = parent

    matched: list[Erratum] = []
    for erratum in errata:
        if erratum.chunk_id and erratum.chunk_id in chunk_ids:
            matched.append(erratum)
            continue
        anchor = erratum.node_id
        if not anchor:
            continue
        if anchor in hit_node_ids or anchor in ancestors:
            matched.append(erratum)
    return matched


async def errata_by_hit(
    db: AsyncSession,
    hits: list[dict],
) -> list[list[dict]]:
    """Confirmed errata for each hit, with ancestor matching preserved.

    ``confirmed_errata_hint`` returns the union over all hits. Callers that
    attach errata to individual hits used to filter that union by exact
    ``node_id`` equality, which silently dropped corrections anchored to an
    ancestor (a confirmed erratum on 第12章 never appeared when searching
    12.3.2). This keeps the per-hit association: each hit is matched with
    the same chunk/ancestor-chain rule ``errata_for_chunks`` already uses.
    """
    out: list[list[dict]] = []
    for hit in hits:
        doc_id = hit.get("doc_id")
        if not doc_id:
            out.append([])
            continue
        node_ids = [hit["node_id"]] if hit.get("node_id") else None
        errata = await errata_for_chunks(
            db, doc_id, list(hit.get("chunk_ids") or []), node_ids
        )
        seen: set[int] = set()
        items: list[dict] = []
        for erratum in errata:
            if erratum.id in seen:
                continue
            seen.add(erratum.id)
            items.append(erratum_out(erratum))
        out.append(items)
    return out


async def confirmed_errata_hint(
    db: AsyncSession,
    hits: list[dict],
) -> list[dict]:
    """Return confirmed errata matching the retrieved hits, as dicts ready
    to embed in a search/ask/read response."""
    by_doc: dict[str, dict[str, list[int]]] = {}
    for hit in hits:
        doc_id = hit.get("doc_id")
        if not doc_id:
            continue
        entry = by_doc.setdefault(doc_id, {"chunk_ids": [], "node_ids": []})
        if hit.get("chunk_ids"):
            entry["chunk_ids"].extend(hit["chunk_ids"])
        if hit.get("node_id"):
            entry["node_ids"].append(hit["node_id"])

    out: list[dict] = []
    for doc_id, ids in by_doc.items():
        for erratum in await errata_for_chunks(
            db,
            doc_id,
            ids["chunk_ids"],
            ids["node_ids"] or None,
        ):
            out.append(erratum_out(erratum))
    return out


def erratum_out(erratum: Erratum) -> dict:
    return {
        "id": erratum.id,
        "doc_id": erratum.doc_id,
        "node_id": erratum.node_id,
        "chunk_id": erratum.chunk_id,
        "body": erratum.body,
        "scope": erratum.scope,
        "supersedes_doc_id": erratum.supersedes_doc_id,
        "supersedes_node_id": erratum.supersedes_node_id,
        "status": erratum.status,
        "proposed_by": erratum.proposed_by,
        "confirmed_by": erratum.confirmed_by,
        "activity_id": erratum.activity_id,
        "created_at": erratum.created_at,
        "updated_at": erratum.updated_at,
    }
