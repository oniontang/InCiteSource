"""Submit a validated local file to the durable queue. Adapters own path access."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncEngine

from ..ingest import jobs
from ..ingest.formats import infer_doc_type, normalize_image_mode
from ..ingest.validate import validate_ingest_file


async def enqueue_file(
    engine: AsyncEngine,
    path: Path,
    *,
    source: Literal["web", "mcp"],
    actor: str,
    collection_id: str | None = None,
    image_mode: str = "structured",
    ingest_note: str = "",
    session_id: str | None = None,
    doc_type: str | None = None,
    title: str | None = None,
    job_id: str | None = None,
    size: int | None = None,
) -> dict:
    """Validate before enqueueing. The caller schedules the pump once per batch."""
    await asyncio.to_thread(validate_ingest_file, path)
    mode = normalize_image_mode(image_mode) if infer_doc_type(path) == "image" else "structured"
    return await jobs.create_job(
        engine,
        file_path=path,
        size=size,
        collection_id=collection_id or None,
        image_mode=mode,
        ingest_note=ingest_note,
        actor=actor,
        session_id=session_id,
        source=source,
        doc_type=doc_type,
        title=title,
        job_id=job_id,
    )
