from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.api.dependencies import app_session


router = APIRouter()


@router.get("/api/settings")
async def api_settings(request: Request) -> dict:
    """Effective ingest settings, so the UI shows what actually runs.

    The settings page used to hard-code "1200 / 100" as literal HTML;
    changing .env left the page unchanged. These are read from the same
    Settings object the ingest pipeline uses. The LLM log level is the
    Web-settings override when one exists, else ``.env``.
    """
    from app.config import get_settings as _get_settings
    from app.llm.purpose import load_global

    settings = _get_settings()
    async with app_session(request) as session:
        global_cfg = await load_global(session)
    return {
        "chunk": {
            "maxChars": settings.incite_max_chunk_chars,
            "overlap": settings.incite_chunk_overlap,
        },
        "llm": {
            "configured": bool(
                settings.incite_llm_api_key
                and settings.incite_llm_base_url
                and settings.incite_llm_model
            ),
            "model": settings.incite_llm_model or "",
            "reasoningEffort": settings.incite_llm_reasoning_effort or "",
            "logMode": global_cfg.get("log_mode") or settings.incite_llm_log,
        },
        "readOnly": True,
    }

# ── agents (纲目 / 编修) ──


@router.get("/api/agents")
async def api_agents(request: Request) -> dict:
    """Effective config for both agents plus the shipped defaults.

    The UI diffing against ``defaults`` is what powers "已修改" badges and
    "恢复默认"; prompt text therefore only ever lives in one place.
    """
    from app.llm.purpose import AGENTS, defaults_for, load_config

    async with app_session(request) as session:
        agents = {name: await load_config(session, name) for name in AGENTS}
    return {
        "agents": agents,
        "defaults": {name: defaults_for(name) for name in AGENTS},
    }


@router.put("/api/agents/{name}")
async def api_agents_update(request: Request, name: str, body: dict) -> dict:
    """Persist one agent's settings; validation errors are 400 with a reason."""
    from app.llm.purpose import AGENTS, save_config

    if name not in AGENTS:
        raise HTTPException(status_code=404, detail="unknown agent")
    try:
        async with app_session(request) as session:
            cfg = await save_config(session, name, body)
            await session.commit()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"agent": cfg}


@router.put("/api/settings/llm-log")
async def api_llm_log_update(request: Request, body: dict) -> dict:
    from app.llm.purpose import save_log_mode

    try:
        async with app_session(request) as session:
            mode = await save_log_mode(session, str(body.get("mode") or ""))
            await session.commit()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"logMode": mode}
