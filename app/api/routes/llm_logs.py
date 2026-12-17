from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response


router = APIRouter()


# ── LLM call log / usage (ADR-0002 §10.4) ──


@router.get("/api/llm/calls")
def api_llm_calls(
    request: Request,
    doc_id: str | None = None,
    run_id: str | None = None,
    call_site: str | None = None,
    status: str | None = None,
    since: str | None = None,
    limit: int = Query(default=100, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """Logged LLM calls, newest first, filterable by document or run.

    ``since`` is an ISO-8601 timestamp; records at or after it are
    returned. A malformed value is a 400 rather than silently ignored,
    so a typo in a dashboard URL does not look like "no calls".
    """
    db_path = request.app.state.db_path
    from app.curation import llm_log

    if since:
        try:
            datetime.fromisoformat(since)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"since must be an ISO-8601 timestamp: {since}",
            ) from exc
    data_dir = request.app.state.data_dir or db_path.parent
    filters = dict(
        doc_id=doc_id,
        run_id=run_id,
        call_site=call_site,
        status=status,
        since=since,
    )
    calls = llm_log.read_calls(data_dir, limit=limit, offset=offset, **filters)
    return {"calls": calls, "total": llm_log.count_calls(data_dir, **filters)}


@router.get("/api/llm/usage")
def api_llm_usage(request: Request) -> dict:
    """Totals, per-day, per-run and per-endpoint token aggregates."""
    db_path = request.app.state.db_path
    from app.curation import llm_log

    data_dir = request.app.state.data_dir or db_path.parent
    return llm_log.usage_summary(data_dir)


@router.get("/api/llm/calls/export")
def api_llm_calls_export(
    request: Request,
    format: str = "jsonl",
    doc_id: str | None = None,
    run_id: str | None = None,
    call_site: str | None = None,
    status: str | None = None,
    since: str | None = None,
) -> Response:
    """Download the whole (filtered) call log as JSONL or CSV.

    Same filters as /api/llm/calls but uncapped — an export that stops
    at a page size is not an export. JSONL keeps the records verbatim;
    CSV flattens to one row per call for spreadsheets.
    """
    db_path = request.app.state.db_path
    from app.curation import llm_log

    fmt = (format or "jsonl").lower()
    if fmt not in ("jsonl", "csv"):
        raise HTTPException(status_code=400, detail="format must be jsonl or csv")
    if since:
        try:
            datetime.fromisoformat(since)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"since must be an ISO-8601 timestamp: {since}",
            ) from exc
    data_dir = request.app.state.data_dir or db_path.parent
    body, media, filename = llm_log.export_calls(
        data_dir,
        doc_id=doc_id,
        run_id=run_id,
        call_site=call_site,
        status=status,
        since=since,
        format=fmt,
    )
    return Response(
        content=body,
        media_type=f"{media}; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/api/llm/calls/{call_id}/export")
def api_llm_call_detail_export(request: Request, call_id: str) -> Response:
    """One call's complete input and output as a JSON download.

    ``full`` log mode writes a per-call detail file with the verbatim
    prompt and response — this endpoint exports that. Calls logged in
    ``meta`` mode (or before the detail file existed) fall back to their
    JSONL record, which carries previews only.
    """
    db_path = request.app.state.db_path
    from app.curation import llm_log

    data_dir = request.app.state.data_dir or db_path.parent
    record, media, filename = llm_log.export_call_detail(data_dir, call_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"call not found: {call_id}")
    return Response(
        content=json.dumps(record, ensure_ascii=False, indent=2),
        media_type=f"{media}; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
