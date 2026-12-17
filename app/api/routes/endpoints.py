from __future__ import annotations

import asyncio

import sqlalchemy
from fastapi import APIRouter, HTTPException, Request

from app.llm.client import LLMError, llm_complete
from app.llm.endpoints import endpoint_out
from app.models import ModelEndpoint
from app.api.dependencies import app_session
from app.api.schemas import EndpointIn


router = APIRouter()


# ── model endpoints ──
async def _endpoint_row(request: Request, endpoint_id: str) -> ModelEndpoint:
    async with app_session(request) as session:
        row = await session.get(ModelEndpoint, endpoint_id)
    if row is None:
        raise HTTPException(status_code=404, detail="endpoint not found")
    return row


@router.get("/api/endpoints")
async def api_endpoints_list(request: Request) -> dict:
    async with app_session(request) as session:
        rows = (
            (await session.execute(sqlalchemy.select(ModelEndpoint).order_by(ModelEndpoint.created_at)))
            .scalars()
            .all()
        )
    return {"endpoints": [endpoint_out(row) for row in rows]}


@router.post("/api/endpoints")
async def api_endpoints_create(request: Request, body: EndpointIn) -> dict:
    async with app_session(request) as session:
        row = ModelEndpoint(
            name=body.name,
            base_url=body.base_url,
            api_key=body.api_key,
            model=body.model,
            reasoning_effort=body.reasoning_effort or None,
            enabled=int(body.enabled),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return {"endpoint": endpoint_out(row)}


@router.put("/api/endpoints/{endpoint_id}")
async def api_endpoints_update(request: Request, endpoint_id: str, body: EndpointIn) -> dict:
    async with app_session(request) as session:
        row = await session.get(ModelEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="endpoint not found")
        row.name = body.name
        row.base_url = body.base_url
        row.model = body.model
        row.reasoning_effort = body.reasoning_effort or None
        row.enabled = int(body.enabled)
        if body.api_key:
            row.api_key = body.api_key
        await session.commit()
        await session.refresh(row)
        return {"endpoint": endpoint_out(row)}


@router.delete("/api/endpoints/{endpoint_id}")
async def api_endpoints_delete(request: Request, endpoint_id: str) -> dict:
    async with app_session(request) as session:
        row = await session.get(ModelEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="endpoint not found")
        await session.delete(row)
        await session.commit()
    return {"deleted": endpoint_id}


@router.post("/api/endpoints/{endpoint_id}/test")
async def api_endpoints_test(request: Request, endpoint_id: str) -> dict:
    row = await _endpoint_row(request, endpoint_id)
    import time as _time

    from app.config import Settings as _Settings

    started = _time.monotonic()
    settings = _Settings(
        incite_llm_api_key=row.api_key,
        incite_llm_base_url=row.base_url,
        incite_llm_model=row.model,
        incite_llm_reasoning_effort=row.reasoning_effort or "",
    )
    try:
        # sync httpx call — run in a thread so the event loop keeps serving;
        # reasoning models may spend the whole 1-token budget on reasoning,
        # so a null content still proves the endpoint is reachable
        await asyncio.to_thread(
            llm_complete, "ping", settings, max_tokens=1, retries=0, require_content=False
        )
    except LLMError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "elapsed_ms": int((_time.monotonic() - started) * 1000),
        }
    return {
        "ok": True,
        "elapsed_ms": int((_time.monotonic() - started) * 1000),
        "model": row.model,
        "base_url": row.base_url,
    }


@router.get("/api/endpoints/default")
async def api_endpoints_default_get(request: Request) -> dict:
    async with app_session(request) as session:
        row = (
            await session.execute(
                sqlalchemy.select(ModelEndpoint).where(
                    ModelEndpoint.enabled.is_(True),
                    ModelEndpoint.is_default.is_(True),
                )
            )
        ).scalar_one_or_none()
    return {"default": endpoint_out(row) if row else None}


@router.get("/api/endpoints/magpie/probe")
async def api_endpoints_magpie_probe(request: Request) -> dict:
    """Detect a magpie local model gateway on the default port.

    Never raises: gateway down, a non-magpie service on the port, or an
    unreadable model catalog all collapse to ``available: false`` — the
    user then adds the endpoint by hand as usual.
    """
    import httpx

    host = "http://127.0.0.1:3425"

    def _probe() -> dict:
        with httpx.Client(timeout=1.5) as client:
            try:
                hello = client.get(f"{host}/api/hello").json()
            except (httpx.HTTPError, OSError, ValueError):
                return {"available": False, "reason": "gateway not reachable"}
            if not isinstance(hello, dict) or hello.get("name") != "magpie":
                return {"available": False, "reason": "port occupied by another service"}
            try:
                catalog = client.get(f"{host}/v1/models").json()
            except (httpx.HTTPError, OSError, ValueError):
                return {"available": False, "reason": "models catalog not readable"}
            raw = catalog.get("data") if isinstance(catalog, dict) else None
            models = []
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("id"):
                        levels = [
                            lv.get("effort")
                            for lv in (
                                item.get("supported_reasoning_levels") or []
                            )
                            if isinstance(lv, dict) and lv.get("effort")
                        ]
                        models.append(
                            {
                                "id": item["id"],
                                "reasoning_levels": levels,
                                **(
                                    {"display_name": item["display_name"]}
                                    if item.get("display_name")
                                    else {}
                                ),
                            }
                        )
            return {"available": True, "base_url": f"{host}/v1", "models": models}

    return await asyncio.to_thread(_probe)


@router.put("/api/endpoints/{endpoint_id}/default")
async def api_endpoints_default_set(request: Request, endpoint_id: str) -> dict:
    async with app_session(request) as session:
        row = await session.get(ModelEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="endpoint not found")
        current = (
            await session.execute(
                sqlalchemy.select(ModelEndpoint).where(ModelEndpoint.is_default.is_(True))
            )
        ).scalars().all()
        for other in current:
            other.is_default = False
        row.is_default = True
        row.enabled = True
        await session.commit()
        return {"default": endpoint_out(row)}
