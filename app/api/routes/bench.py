from __future__ import annotations

import json

import sqlalchemy
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.db import session_factory
from app.ingest.bench import run_scenario
from app.models import Document, ModelEndpoint, OcrEndpoint, TocBenchRun, TocBenchScenario
from app.api.dependencies import app_engine, app_session
from app.api.schemas import BenchIn


router = APIRouter()


# ── TOC bench ──
def _scenario_out(row: TocBenchScenario) -> dict:
    return {
        "id": row.id,
        "doc_ids": json.loads(row.doc_ids),
        "endpoint_ids": json.loads(row.endpoint_ids),
        "ocr_endpoint_ids": json.loads(row.ocr_endpoint_ids)
        if row.ocr_endpoint_ids
        else ["cached"],
        "status": row.status,
        "error": row.error,
        "created_at": row.created_at,
        "finished_at": row.finished_at,
    }

def _run_out(row: TocBenchRun) -> dict:
    return {
        "id": row.id,
        "scenario_id": row.scenario_id,
        "doc_id": row.doc_id,
        "endpoint_id": row.endpoint_id,
        "side": row.side,
        "status": row.status,
        "error": row.error,
        "node_count": row.node_count,
        "validate_errors": row.validate_errors,
        "validate_warnings": row.validate_warnings,
        "coverage": row.coverage,
        "score": json.loads(row.score_json) if row.score_json else None,
        "elapsed_ms": row.elapsed_ms,
        "endpoint_name": row.endpoint_name,
        "base_url": row.base_url,
        "model": row.model,
        "ocr_endpoint_id": row.ocr_endpoint_id,
        "ocr_label": row.ocr_label,
        "ocr_status": row.ocr_status,
        "ocr_elapsed_ms": row.ocr_elapsed_ms,
        "ocr_error": row.ocr_error,
    }


@router.post("/api/bench")
async def api_bench_submit(request: Request, body: BenchIn, background_tasks: BackgroundTasks) -> dict:
    from app.config import Settings as _Settings
    from app.llm.endpoints import active_endpoint

    async with app_session(request) as session:
        # the default endpoint must exist: no silent rule-only runs
        resolved = await active_endpoint(session, _Settings())
        if resolved is None:
            raise HTTPException(
                status_code=400,
                detail="no active endpoint configured; set a default endpoint first",
            )
        for doc_id in body.doc_ids:
            if await session.get(Document, doc_id) is None:
                raise HTTPException(status_code=404, detail=f"document not found: {doc_id}")
        for endpoint_id in body.endpoint_ids:
            if await session.get(ModelEndpoint, endpoint_id) is None:
                raise HTTPException(status_code=404, detail=f"endpoint not found: {endpoint_id}")
        ocr_choices = body.ocr_endpoint_ids or ["cached"]
        for choice in ocr_choices:
            if choice in {"cached", "text"}:
                continue
            if await session.get(OcrEndpoint, choice) is None:
                raise HTTPException(
                    status_code=404, detail=f"OCR endpoint not found: {choice}"
                )

        scenario = TocBenchScenario(
            doc_ids=json.dumps(body.doc_ids),
            endpoint_ids=json.dumps(body.endpoint_ids),
            ocr_endpoint_ids=json.dumps(ocr_choices),
            status="processing",
        )
        session.add(scenario)
        await session.commit()
        await session.refresh(scenario)
        scenario_id = scenario.id

    background_tasks.add_task(
        run_scenario,
        scenario_id,
        list(body.doc_ids),
        list(body.endpoint_ids),
        _Settings(),
        session_factory(app_engine(request.app)),
        None,
        ocr_choices,
    )
    async with app_session(request) as session:
        row = await session.get(TocBenchScenario, scenario_id)
        return {"scenario": _scenario_out(row)}


@router.get("/api/bench")
async def api_bench_list(request: Request) -> dict:
    async with app_session(request) as session:
        rows = (
            (
                await session.execute(
                    sqlalchemy.select(TocBenchScenario).order_by(TocBenchScenario.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
    return {"scenarios": [_scenario_out(row) for row in rows]}


@router.get("/api/bench/{scenario_id}")
async def api_bench_detail(request: Request, scenario_id: str) -> dict:
    async with app_session(request) as session:
        scenario = await session.get(TocBenchScenario, scenario_id)
        if scenario is None:
            raise HTTPException(status_code=404, detail="scenario not found")
        runs = (
            (
                await session.execute(
                    sqlalchemy.select(TocBenchRun)
                    .where(TocBenchRun.scenario_id == scenario_id)
                    .order_by(TocBenchRun.id)
                )
            )
            .scalars()
            .all()
        )
    return {"scenario": _scenario_out(scenario), "runs": [_run_out(row) for row in runs]}


@router.delete("/api/bench/{scenario_id}")
async def api_bench_delete(request: Request, scenario_id: str) -> dict:
    async with app_session(request) as session:
        scenario = await session.get(TocBenchScenario, scenario_id)
        if scenario is None:
            raise HTTPException(status_code=404, detail="scenario not found")
        await session.delete(scenario)
        await session.commit()
    return {"deleted": scenario_id}
