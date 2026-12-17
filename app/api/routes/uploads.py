from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, UploadFile, Request

from app.ingest import jobs as jobs_mod
from app.services.ingest import enqueue_file
from app.models import new_uuid
from app.api.dependencies import app_engine, require_document
from app.curation.issues import doc_summaries as _doc_summaries
from app.ingest.validate import (
    display_ingest_error as _display_ingest_error,
    MAX_UPLOAD_BYTES as _MAX_UPLOAD_BYTES,
)


logger = logging.getLogger(__name__)


router = APIRouter()


# ── uploads ────────────────────────────────────────────────────────
# Ingest is the one write path that can take minutes (OCR), so the POST
# only streams the file to disk and hands it to a background task. The
# returned upload id is polled for status; the document itself appears
# in the normal library list once ingest commits it.
async def _run_upload(app: FastAPI, upload_id: str) -> None:
    """Kick the durable job layer; the child does the work.

    Parsing happens in a detached child (``app.cli ingest --job-id``)
    that also writes the collection, the 入库备注 and the terminal
    state, so the result survives this server restarting. This task only
    starts the queue.
    """

    try:
        await jobs_mod.pump(
            app_engine(app),
            db_path=Path(app.state.db_path),
            data_dir=Path(app.state.data_dir),
        )
    except Exception:
        logger.exception("upload %s could not be started", upload_id)


@router.post("/api/uploads")
async def api_upload(
    request: Request,
    file: UploadFile = File(...),
    collection_id: str | None = Form(default=None, alias="collectionId"),
    image_mode: str = Form(default="structured", alias="imageMode"),
    ingest_note: str = Form(default="", alias="ingestNote"),
    actor: str = Form(default="human", alias="actor"),
) -> dict:
    from app.ingest.formats import TABLE_SUFFIXES, infer_doc_type

    name = (
        (file.filename or "")
        .replace("\\", "/")
        .rsplit("/", 1)[-1]
        .strip()
        .replace("\x00", "")
        .replace(":", "_")
    )
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="文件名无效")
    if infer_doc_type(Path(name)) is None:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件类型：{Path(name).suffix or '（无扩展名）'}",
        )
    if Path(name).suffix.lower() in TABLE_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail="Excel / CSV 上传暂未开放，请先导出为 PDF 或文本后再上传",
        )
    if len(ingest_note) > 20000:
        raise HTTPException(status_code=400, detail="入库备注过长（上限 20000 字）")

    upload_id = new_uuid()
    upload_dir = request.app.state.data_dir / "uploads" / upload_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = upload_dir / name
    size = 0
    try:
        # Write chunks off the event loop. Uploading to a slow disk while we
        # hold the loop would stall every other request (the status poll,
        # the library page) for the length of the write. Each 1 MiB write
        # is dispatched to a worker thread; memory stays bounded because we
        # still stream instead of buffering the whole file.
        handle = await asyncio.to_thread(target.open, "wb")
        try:
            while True:
                piece = await file.read(1024 * 1024)
                if not piece:
                    break
                size += len(piece)
                if size > _MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413, detail="文件超过 200 MB 上限"
                    )
                await asyncio.to_thread(handle.write, piece)
        finally:
            await asyncio.to_thread(handle.close)
    except Exception:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise
    finally:
        await file.close()
    if size == 0:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="文件为空")

    try:
        job = await enqueue_file(
            app_engine(request.app), target, source="web", actor=actor or "human",
            collection_id=collection_id, image_mode=image_mode, ingest_note=ingest_note,
            job_id=upload_id, size=size,
        )
    except ValueError as exc:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    task = asyncio.create_task(_run_upload(request.app, upload_id))
    request.app.state.upload_tasks.add(task)
    task.add_done_callback(request.app.state.upload_tasks.discard)
    return {"upload": jobs_mod.upload_record(job)}


@router.get("/api/uploads/{upload_id}")
async def api_upload_status(request: Request, upload_id: str) -> dict:
    """Read a job from the database, so a restart does not lose it.

    The record used to live in ``app.state.uploads`` (memory); a job
    that outlived a restart answered 404 while its document could be
    ``ready``. Now the row is durable and the status is derived from the
    live document, so the same words appear here and in ``/api/jobs``.
    """
    db_path = request.app.state.db_path

    job = await jobs_mod.get_job(app_engine(request.app), upload_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail="没有这个上传任务。服务重启后任务仍在库中，请核对 id；"
            "若文档已入库，可在文档列表按文件名或 content_hash 检索。",
        )
    payload = jobs_mod.upload_record(job)
    if payload.get("docId"):
        try:
            row = require_document(db_path, payload["docId"])
            payload["document"] = {
                "id": row["id"],
                "title": row["title"],
                "status": row["status"],
                "error": row["error"],
                "collectionId": row["collection_id"],
            }
        except HTTPException:
            pass
    return {"upload": payload}


@router.get("/api/jobs")
async def api_jobs(request: Request) -> dict:
    """The ingest queue: documents that are not ready yet.

    Rows carry the live stage/percent/scheme written by ingest, so the
    page shows what is happening instead of a bare "解析中". Jobs that
    have not reached the database yet (still ``queued``) come from the
    durable ``ingest_jobs`` table, so they survive a restart too.
    """
    db_path = request.app.state.db_path

    documents = _doc_summaries(db_path, request.app.state.data_dir)
    # Include running jobs, not just queued ones: a parsing job holds the
    # collection / image mode / 入库备注 that the 「重新上传」 prefill needs,
    # and the document row does not.
    active_jobs = await jobs_mod.list_jobs(
        app_engine(request.app), statuses=jobs_mod.ACTIVE_STATUSES, limit=200
    )

    def job_for(doc_id: str | None, file_path: str | None) -> dict | None:
        """The durable job that produced this document, if any.

        The job holds what the document does not (the requested
        collection, image mode and 入库备注), which is exactly what the
        「重新上传」 prefill needs. Unlike the old in-memory record it is
        still there after a restart.
        """
        for job in active_jobs:
            if doc_id and job.get("doc_id") == doc_id:
                return job
        if file_path:
            for job in active_jobs:
                if job.get("file_path") == file_path:
                    return job
        return None

    jobs = []
    seen_job_ids: set[str] = set()
    for doc in documents:
        if doc["status"] == "ready":
            continue
        failed = doc["status"] == "failed"
        job = job_for(doc["id"], doc.get("filePath")) or {}
        if job.get("id"):
            seen_job_ids.add(job["id"])
        plan = doc.get("plan") or ""
        jobs.append(
            {
                "id": doc["id"],
                "docId": doc["id"],
                "name": doc["filename"],
                "type": doc["type"],
                "status": doc["status"],
                "stage": doc.get("stage") or ("解析失败" if failed else "解析中"),
                "progress": doc.get("progress")
                if doc.get("progress") is not None
                else (100 if failed else 0),
                "plan": doc.get("plan"),
                "ns": doc["ns"],
                "error": _display_ingest_error(doc["error"]),
                "time": doc["updatedAt"],
                "startedAt": doc["createdAt"],
                # Retry prefill: the original file comes from
                # /api/documents/{id}/file, these are the choices.
                "canRetry": failed,
                "collectionId": job.get("collection_id")
                or doc.get("collectionId"),
                "imageMode": job.get("image_mode")
                or ("text" if "纯文本" in plan else "structured"),
                "ingestNote": job.get("ingest_note")
                or doc.get("ingestNote"),
            }
        )

    # Queued jobs that have not created a document yet.
    for job in active_jobs:
        if job["id"] in seen_job_ids:
            continue
        if job.get("doc_id"):
            continue
        jobs.append(
            {
                "id": job["id"],
                "docId": None,
                "name": job.get("filename") or "未命名",
                "type": "上传",
                "status": "queued",
                "stage": job.get("stage") or "排队等待解析",
                "progress": job.get("progress") or 0,
                "plan": "OCR 结构化"
                if job.get("image_mode") != "text"
                else "OCR 纯文本",
                "ns": job.get("namespace") or "shared",
                "error": None,
                "time": job.get("created_at"),
                "startedAt": job.get("created_at"),
                "canRetry": False,
                "collectionId": job.get("collection_id"),
                "imageMode": job.get("image_mode") or "structured",
                "ingestNote": job.get("ingest_note") or "",
            }
        )
    jobs.sort(key=lambda job: job.get("time") or "", reverse=True)
    return {"jobs": jobs}
