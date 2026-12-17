from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.dependencies import app_engine
from app.api.schemas import RestoreBaselineIn
from app.services import curation

router = APIRouter()


@router.get("/api/documents/{doc_id}/baselines")
async def api_document_baselines(request: Request, doc_id: str) -> dict:
    """Every baseline for one document, newest first, plus whether the
    newest still matches the document's current content hash."""
    try:
        return await curation.list_baselines(app_engine(request.app), doc_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/documents/{doc_id}/restore-baseline")
async def api_restore_baseline(request: Request, doc_id: str, body: RestoreBaselineIn) -> dict:
    """Replace the document's derived rows with a baseline snapshot.

    The current state is snapshotted first, so a restore is itself
    undoable; a ``curation_outcomes`` row records who restored and to
    which baseline.
    """
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="confirm must be true: restoring discards curator changes",
        )
    try:
        return await curation.restore_baseline(
            app_engine(request.app), doc_id, body.baseline_id,
            force=body.force, actor="human:web",
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        message = str(exc)
        if message.startswith("content hash mismatch"):
            raise HTTPException(
                status_code=409,
                detail={"message": message, "code": "hash_mismatch", "can_force": True},
            ) from exc
        raise HTTPException(status_code=409, detail=message) from exc


@router.get("/api/curation")
async def api_curation(
    request: Request,
    doc_id: str | None = None,
    verdict: str | None = "pending",
    limit: int = Query(default=100, le=500),
) -> dict:
    """Maintenance proposals, pending approval by default.

    Each row carries its ops and their per-op outcomes so the quality
    page can show *what* would change, not just that something would.
    """
    return await curation.list_proposals(
        app_engine(request.app), doc_id=doc_id, verdict=verdict, limit=limit,
    )


@router.post("/api/curation/{proposal_id}/approve")
async def api_curation_approve(request: Request, proposal_id: str) -> dict:
    """Approve the pending ops of one proposal.

    Ops are re-validated at approval time; anything that no longer
    passes is reported rather than applied blind.
    """
    try:
        return await curation.approve(app_engine(request.app), request.app.state.data_dir, proposal_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/curation/{proposal_id}/reject")
async def api_curation_reject(request: Request, proposal_id: str) -> dict:
    """Reject a pending proposal; nothing is applied."""
    try:
        return await curation.reject(app_engine(request.app), proposal_id, actor="human:web")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/curation/{proposal_id}/undo")
async def api_curation_undo(request: Request, proposal_id: str) -> dict:
    """Restore the state before one applied proposal.

    Uses the proposal's pre-write snapshot. Proposals written before
    snapshots existed fall back to the document's adoption baseline and
    say so (``mode: "baseline"``, ``stepwise: false``) instead of
    pretending it was a surgical undo.
    """
    try:
        return await curation.undo(app_engine(request.app), request.app.state.data_dir, proposal_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
