"""Ingest model configuration for one library."""

from __future__ import annotations

import json
import logging

from sqlalchemy.ext.asyncio import AsyncEngine

from ..config import Settings
from ..db import session_factory
from ..models import Document


logger = logging.getLogger(__name__)


async def _resolve_ocr_settings(engine: AsyncEngine, settings: Settings) -> Settings:
    """OCR config for this ingest: DB default endpoint, else .env.

    Read from the selected library on each ingest so endpoint changes take
    effect without a restart. Missing or unreadable config falls back to settings.
    """
    try:
        from ..ocr.endpoints import active_ocr_endpoint

        Session = session_factory(engine)
        async with Session() as db:
            resolved = await active_ocr_endpoint(db, settings)
    except Exception:
        logger.warning("OCR endpoint resolution failed; using .env", exc_info=True)
        return settings
    if resolved is None:
        logger.info("No database OCR endpoint, using configured defaults")
        return settings
    return resolved["settings"]


async def _resolve_llm_settings(
    engine: AsyncEngine, settings: Settings
) -> tuple[Settings, str | None]:
    """LLM config for this ingest: 纲目's bound endpoint, DB default, else .env.

    Mirrors ``_resolve_ocr_settings`` so the endpoint configured in the UI
    is the one ingest-time TOC parsing actually calls. The 纲目 config
    (prompts / tuning / enabled switch) rides along on the returned
    Settings, so ``llm_toc`` needs no extra arguments. Returns
    ``(settings, endpoint_name)``; ``endpoint_name`` is None when the
    .env path (or no LLM at all) applies.
    """
    try:
        from ..llm.purpose import resolve_runtime

        Session = session_factory(engine)
        async with Session() as db:
            resolved, endpoint_name, _cfg = await resolve_runtime(
                db, "gangmu", settings
            )
    except Exception:
        logger.warning("LLM endpoint resolution failed; using .env", exc_info=True)
        return settings, None
    if resolved is None:
        logger.warning(
            "no LLM endpoint for 纲目 (bound + DB default + .env all empty); "
            "TOC building takes the deterministic path"
        )
        return settings, None
    return resolved, endpoint_name


async def _attach_gangmu_lessons(
    engine, doc_id: str, settings: Settings
) -> Settings:
    """Attach lessons relevant to this document to the 纲目 config (§5.5).

    Retrieval is keyword-based over the document title plus "目录 TOC"
    (``activity.lessons.lesson_search``); the block rides on
    ``settings.incite_gangmu["lessons"]`` and is appended to the
    transform / verify / fix prompts. Advisory only: any failure — no
    engine, empty table, odd row — returns the settings untouched.
    """
    try:
        from app.activity.lessons import lesson_search

        Session = session_factory(engine)
        async with Session() as db:
            doc = await db.get(Document, doc_id)
            if doc is None:
                return settings
            lessons = await lesson_search(db, f"{doc.title or ''} 目录 TOC", top_k=4)
        if not lessons:
            return settings
        # Lessons come from any MCP client, so they enter the prompt as
        # untrusted data: one JSON record per line, control characters and
        # delimiter tags stripped, per-field and total length capped. The
        # consumer (llm_toc._lessons_hint) wraps the block in an explicit
        # "data, not instructions" envelope.
        lines: list[str] = []
        for lesson in lessons:
            record = {
                "author": _clip_lesson(lesson.author_agent, 40),
                "trigger": _clip_lesson(lesson.trigger, 200),
                "issue": _clip_lesson(lesson.issue, 300),
                "solution": _clip_lesson(lesson.solution, 300),
            }
            lines.append(json.dumps(record, ensure_ascii=False))
        block = "\n".join(lines)[:2000]
        cfg = dict(settings.incite_gangmu or {})
        cfg["lessons"] = block
        return settings.model_copy(update={"incite_gangmu": cfg})
    except Exception:
        logger.warning("纲目 lesson retrieval failed; continuing without", exc_info=True)
        return settings


def _clip_lesson(value, limit: int) -> str:
    """One lesson field, safe to place inside the data envelope."""
    text = "".join(ch for ch in str(value or "") if ch in "\n\t" or ch.isprintable())
    text = text.replace("<lessons-data", "[lessons-data").replace(
        "</lessons-data", "[/lessons-data"
    )
    return text[:limit]
