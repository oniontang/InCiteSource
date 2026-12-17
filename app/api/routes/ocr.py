from __future__ import annotations

import sqlalchemy
from fastapi import APIRouter, HTTPException, Request

from app.models import OcrEndpoint
from app.ocr.endpoints import ocr_endpoint_out
from app.api.dependencies import app_session
from app.api.schemas import OcrEndpointIn


router = APIRouter()


# ── OCR endpoints ──
def _ocr_endpoint_out(row: OcrEndpoint) -> dict:
    return ocr_endpoint_out(row)

async def _ocr_endpoint_row(request: Request, endpoint_id: str) -> OcrEndpoint:
    async with app_session(request) as session:
        row = await session.get(OcrEndpoint, endpoint_id)
    if row is None:
        raise HTTPException(status_code=404, detail="OCR endpoint not found")
    return row


@router.get("/api/ocr/endpoints")
async def api_ocr_endpoints_list(request: Request) -> dict:
    from app.config import Settings as _Settings
    from app.ocr.endpoints import active_ocr_endpoint

    async with app_session(request) as session:
        rows = (
            (
                await session.execute(
                    sqlalchemy.select(OcrEndpoint).order_by(OcrEndpoint.created_at)
                )
            )
            .scalars()
            .all()
        )
        resolved = await active_ocr_endpoint(session, _Settings())
    return {
        "endpoints": [_ocr_endpoint_out(row) for row in rows],
        "active": {
            "name": resolved["name"],
            "provider": resolved["provider"],
            "source": "db" if resolved["name"] != "env" else "env",
        }
        if resolved
        else None,
    }


@router.post("/api/ocr/endpoints")
async def api_ocr_endpoints_create(request: Request, body: OcrEndpointIn) -> dict:
    async with app_session(request) as session:
        row = OcrEndpoint(
            name=body.name,
            provider=body.provider,
            base_url=body.base_url,
            api_key=body.api_key,
            model=body.model,
            enabled=int(body.enabled),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return {"endpoint": _ocr_endpoint_out(row)}


@router.put("/api/ocr/endpoints/{endpoint_id}")
async def api_ocr_endpoints_update(request: Request, endpoint_id: str, body: OcrEndpointIn) -> dict:
    async with app_session(request) as session:
        row = await session.get(OcrEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="OCR endpoint not found")
        row.name = body.name
        row.provider = body.provider
        row.base_url = body.base_url
        row.model = body.model
        row.enabled = int(body.enabled)
        if body.api_key:  # empty keeps the stored key
            row.api_key = body.api_key
        await session.commit()
        await session.refresh(row)
        return {"endpoint": _ocr_endpoint_out(row)}


@router.delete("/api/ocr/endpoints/{endpoint_id}")
async def api_ocr_endpoints_delete(request: Request, endpoint_id: str) -> dict:
    async with app_session(request) as session:
        row = await session.get(OcrEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="OCR endpoint not found")
        await session.delete(row)
        await session.commit()
    return {"deleted": endpoint_id}


@router.post("/api/ocr/endpoints/{endpoint_id}/test")
async def api_ocr_endpoints_test(request: Request, endpoint_id: str) -> dict:
    row = await _ocr_endpoint_row(request, endpoint_id)
    from app.config import Settings as _Settings
    from app.ocr.endpoints import _endpoint_settings
    from app.ocr.providers import build_ocr_provider

    settings = _Settings()
    try:
        provider = build_ocr_provider(_endpoint_settings(settings, row))
    except Exception as exc:
        return {"ok": False, "error": str(exc), "elapsed_ms": 0}
    return await provider.probe()


@router.put("/api/ocr/endpoints/{endpoint_id}/default")
async def api_ocr_endpoints_default_set(request: Request, endpoint_id: str) -> dict:
    async with app_session(request) as session:
        row = await session.get(OcrEndpoint, endpoint_id)
        if row is None:
            raise HTTPException(status_code=404, detail="OCR endpoint not found")
        current = (
            await session.execute(
                sqlalchemy.select(OcrEndpoint).where(OcrEndpoint.is_default.is_(True))
            )
        ).scalars().all()
        for other in current:
            other.is_default = False
        row.is_default = True
        row.enabled = True
        await session.commit()
        return {"default": _ocr_endpoint_out(row)}

# ── OCR provider catalog (for the endpoint form) ──


@router.get("/api/ocr/providers")
def api_ocr_providers(request: Request) -> dict:
    """Provider catalog: defaults for the "new endpoint" form.

    The default base_url/model per provider comes from .env, so the form
    can pre-fill them; keys are never echoed.
    """
    from app.config import Settings as _Settings
    from app.ocr.providers import SUPPORTED_PROVIDERS

    settings = _Settings()
    providers = []
    for name in SUPPORTED_PROVIDERS:
        if name == "paddle":
            base_url, model = (
                settings.paddleocr_api_url,
                settings.paddleocr_api_model,
            )
        elif name == "mistral":
            base_url, model = settings.mistral_api_url, settings.mistral_ocr_model
        elif name == "mineru":
            base_url, model = settings.mineru_api_url, settings.mineru_model_version
        else:
            base_url, model = settings.azure_di_endpoint, settings.azure_di_model
        providers.append(
            {"name": name, "base_url": base_url, "model": model}
        )
    return {"providers": providers, "supported": list(SUPPORTED_PROVIDERS)}
