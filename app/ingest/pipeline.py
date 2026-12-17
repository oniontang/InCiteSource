"""Orchestrate ingest, staged rebuilds and final publication."""

from __future__ import annotations

import hashlib
import logging
import time
from contextlib import nullcontext
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..config import Settings, get_settings
from ..db import session_factory
from ..models import Document, utcnow_iso
from ..ocr.parser import page_text
from ..ocr.providers import BaseOcrProvider
from .publication import StagedFiles, stage_rebuild
from .provenance import build_run, record_run
# Keep the original import surface for callers of pipeline helpers.
from .formats import (
    IMAGE_SUFFIXES,
    TABLE_SUFFIXES,
    infer_doc_type,
    IMAGE_MODES,
    normalize_image_mode,
    guess_parse_plan,
    parse_stage,
    parse_plan_label,
)
from .text_sources import parse_markdown, parse_xlsx, parse_csv
from .parsing import (
    BOOKMARKS_FILE,
    save_bookmarks,
    load_bookmarks,
    read_pdf_bookmarks,
    _prefer_outline_bookmarks,
    image_to_pdf,
    _docx_direct_has_text,
    _parse,
)
from .media import _image_headers, _local_image_source, prepare_resources, backfill_images
from .indexing import PreparedIndex, prepare_index, persist_index
from .runtime import (
    _resolve_ocr_settings,
    _resolve_llm_settings,
    _attach_gangmu_lessons,
)
from .state import (
    _set_doc_state,
    _mark_ingest_failed,
    _record_failure_run,
    _clear_derived_rows,
    _open_ingest_row,
)


logger = logging.getLogger(__name__)


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


async def ingest_path(
    path: Path,
    namespace: str = "shared",
    doc_type: str | None = None,
    doc_date: str | None = None,
    ocr_client: BaseOcrProvider | None = None,
    settings: Settings | None = None,
    image_mode: str = "structured",
    force: bool = False,
    force_ocr: bool = False,
    title: str | None = None,
    *,
    engine: AsyncEngine,
) -> str:
    """Ingest one file. ``force`` re-parses an already-ingested file in
    place; ``force_ocr`` additionally skips direct text extraction.

    Returns the document id. Callers that need to know whether this run
    actually parsed (vs. finding the same bytes already present) should use
    :func:`ingest_path_result` instead.
    """
    doc_id, _parsed = await ingest_path_result(
        path,
        namespace=namespace,
        doc_type=doc_type,
        doc_date=doc_date,
        ocr_client=ocr_client,
        settings=settings,
        image_mode=image_mode,
        force=force,
        force_ocr=force_ocr,
        title=title,
        engine=engine,
    )
    return doc_id


async def ingest_path_result(
    path: Path,
    namespace: str = "shared",
    doc_type: str | None = None,
    doc_date: str | None = None,
    ocr_client: BaseOcrProvider | None = None,
    settings: Settings | None = None,
    image_mode: str = "structured",
    force: bool = False,
    force_ocr: bool = False,
    title: str | None = None,
    *,
    engine: AsyncEngine,
) -> tuple[str, bool]:
    """Ingest one file, returning ``(doc_id, parsed)``.

    ``parsed`` is False when the same bytes were already present (ready or
    in flight) in this namespace and nothing was re-parsed. A concurrent
    ingest of the same bytes also reports False, so a job can record
    ``duplicate`` instead of claiming a parse it did not do.
    """
    settings = settings or get_settings()
    path = Path(path).resolve()
    suffix = path.suffix.lower()
    image_mode = normalize_image_mode(image_mode) if suffix in IMAGE_SUFFIXES else "structured"
    content_hash = _sha256(path)

    doc_id, mode = await _open_ingest_row(
        engine,
        path,
        namespace,
        doc_type,
        doc_date,
        content_hash,
        guess_parse_plan(path, image_mode),
        force=force,
        title=title,
    )
    if mode == "skip":
        return doc_id, False

    rebuild = mode == "rebuild"
    try:
        with stage_rebuild(settings, doc_id) if rebuild else nullcontext() as files:
            await _parse_and_publish(
                engine, doc_id, path, settings, files, ocr_client, image_mode,
                force_ocr, title, doc_type, doc_date,
            )
    except Exception as exc:
        logger.exception("ingest failed for %s", doc_id)
        if rebuild:
            try:
                await _record_failure_run(engine, doc_id, exc)
            except Exception:
                logger.exception("could not record failed rebuild for %s", doc_id)
        else:
            await _mark_ingest_failed(engine, doc_id, exc)
        raise
    return doc_id, True


async def _parse_and_publish(
    engine: AsyncEngine, doc_id: str, path: Path, settings: Settings,
    files: StagedFiles | None, ocr_client: BaseOcrProvider | None,
    image_mode: str, force_ocr: bool, title: str | None,
    doc_type: str | None, doc_date: str | None,
) -> None:
    suffix = path.suffix.lower()
    ocr_settings = (
        await _resolve_ocr_settings(engine, settings)
        if ocr_client is None
        and (
            suffix in {".pdf", ".docx", ".doc"}
            or suffix in IMAGE_SUFFIXES
        )
        else settings
    )
    llm_settings, llm_endpoint_name = await _resolve_llm_settings(engine, settings)
    llm_settings = await _attach_gangmu_lessons(engine, doc_id, llm_settings)
    parse_provenance: dict = {}
    if files is None:
        await _set_doc_state(engine, doc_id, stage=parse_stage(path), progress=15)
    else:
        paths = {"incite_data_dir": files.root}
        settings = settings.model_copy(update=paths)
    ocr_started = time.monotonic()
    parsed = await _parse(
        path,
        doc_id,
        settings,
        ocr_client,
        ocr_settings,
        provenance=parse_provenance,
        image_mode=image_mode,
        force_ocr=force_ocr,
    )
    ocr_elapsed_ms = int((time.monotonic() - ocr_started) * 1000)
    save_bookmarks(settings, doc_id, parsed.bookmarks)
    metadata = dict(
        parse_plan=parse_plan_label(parse_provenance),
        page_count=parsed.page_count,
        char_count=sum(len(page_text(page)) for page in parsed.pages),
    )
    if files is None:
        await _set_doc_state(engine, doc_id, stage="整理结构", progress=60, **metadata)

    toc_trace: dict = {}
    index = await prepare_index(
        doc_id, parsed, llm_settings, plain_text=image_mode == "text" and suffix in IMAGE_SUFFIXES,
        toc_trace=toc_trace, ocr_settings=ocr_settings, resource_settings=settings,
    )
    if toc_trace.get("llm_used"):
        toc_trace["llm_endpoint_name"] = llm_endpoint_name

    async with session_factory(engine)() as db:
        doc = await db.get(Document, doc_id)
        if doc is None:
            raise RuntimeError(f"ingest row disappeared: {doc_id}")
        if files is not None:
            # Old index and metadata stay visible until this transaction commits.
            await _clear_derived_rows(db, doc_id)
            doc.title = title or path.stem
            doc.filename = path.name
            doc.file_path = str(path)
            doc.doc_type = doc_type or infer_doc_type(path)
            doc.doc_date = doc_date
            doc.summary = doc.keywords = None
            for field, value in metadata.items():
                setattr(doc, field, value)
        doc.status = "indexing"
        doc.stage = "切块索引"
        doc.progress = 85
        doc.error = None

        await persist_index(db, doc, index)
        doc.status = "ready"
        doc.stage = "完成"
        doc.progress = 100
        doc.updated_at = utcnow_iso()
        await record_run(
            db,
            build_run(
                doc,
                recorded_by="ingest",
                parse=parse_provenance,
                toc_trace=toc_trace,
                nodes=index.toc,
                ocr_elapsed_ms=ocr_elapsed_ms,
                ocr_cache="pages.json"
                if (settings.ocr_dir / doc_id / "pages.json").exists()
                else "raw.jsonl",
            ),
        )
        if files is not None:
            await files.prepare_paths(db)
            files.publish()
        await db.commit()
        if files is not None:
            files.restore.pop_all()
