from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from app.index.documents import ranked_document_ids
from app.ingest.export import ExportError
from app.api.dependencies import app_engine, app_session
from app.curation.issues import doc_summaries as _doc_summaries
from app.services.documents import (
    document_detail,
    document_chunks,
    document_resource,
    export_document,
    original_file,
    document_provenance,
    page_payload,
    delete_document,
)


router = APIRouter()


# Inline media types for the original-file route. Anything else is served
# as an octet stream so the browser downloads rather than guesses.
_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".gif": "image/gif",
    "image": "image/jpeg",
}


@router.get("/api/documents")
def api_documents(request: Request) -> dict:
    db_path = request.app.state.db_path
    return {"documents": _doc_summaries(db_path, request.app.state.data_dir)}


@router.get("/api/documents/search")
async def api_document_search(
    request: Request,
    q: str = Query(min_length=1),
) -> dict:
    """Document ids matching ``q``, most relevant first.

    The library's 「筛选文档」 box calls this instead of filtering in the
    browser: matching keywords and TOC headings needs the index, and its
    ranking separates the document actually about a topic from its
    siblings whose shared preamble merely lists it.
    """
    async with app_session(request) as session:
        ids = await ranked_document_ids(session, q)
    return {"ids": ids}


@router.get("/api/documents/{doc_id}")
def api_document(request: Request, doc_id: str) -> dict:
    db_path = request.app.state.db_path
    payload = document_detail(db_path, doc_id, request.app.state.data_dir)
    if payload is None:
        raise HTTPException(status_code=404, detail="document not found")
    return payload


@router.delete("/api/documents/{doc_id}")
async def api_document_delete(request: Request, doc_id: str) -> dict:
    """Remove one document: index rows, notes, history and its files.

    Foreign-key cascades already cover the derived rows; the FTS tables
    and the two by-document history tables have no FK, so they are
    cleared here. The files are removed after the commit: a file that
    cannot be deleted must not leave the row stranded in the library.
    """
    try:
        return await delete_document(app_engine(request.app), request.app.state.data_dir, doc_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/documents/{doc_id}/provenance")
def api_document_provenance(request: Request, doc_id: str) -> dict:
    return document_provenance(request.app.state.db_path, doc_id)


@router.get("/api/documents/{doc_id}/chunks")
def api_document_chunks(request: Request, doc_id: str) -> dict:
    """Chunk list without bodies — enough to pick a note anchor."""
    db_path = request.app.state.db_path
    result = document_chunks(db_path, doc_id)
    if result is None:
        raise HTTPException(status_code=404, detail="document not found")
    return result


@router.get("/api/documents/{doc_id}/page/{page}")
def api_page(request: Request, doc_id: str, page: int) -> dict:
    db_path = request.app.state.db_path
    payload = page_payload(db_path, doc_id, page, request.app.state.data_dir)
    if payload is None:
        raise HTTPException(status_code=404, detail="page not available")
    return payload


@router.get("/api/documents/{doc_id}/file")
def api_document_file(request: Request, doc_id: str) -> Response:
    """The original file, for the document header's 打开原文 button.

    Inline, so a browser with a PDF/DOCX viewer shows it instead of
    saving it. Only the path stored at ingest time is served — the
    route never accepts a caller-supplied path.
    """
    db_path = request.app.state.db_path
    try:
        path, filename = original_file(db_path, doc_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type=_MEDIA_TYPES.get(
            path.suffix.lower(), "application/octet-stream"
        ),
        filename=filename,
        content_disposition_type="inline",
    )


@router.get("/api/documents/{doc_id}/export")
def api_document_export(request: Request, doc_id: str) -> Response:
    """ZIP of the parse output this document was built from.

    OCR documents get the vendor ``raw.jsonl`` and, when the provider
    wrote one, the normalized ``pages.json``; documents parsed from
    their text layer get the original file plus pages re-parsed at
    export time. ``manifest.json`` names every file and the channel
    that produced it, so the archive never has to be guessed at later.
    """
    db_path = request.app.state.db_path
    try:
        bundle = export_document(db_path, request.app.state.data_dir, doc_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # RFC 5987: Chinese filenames need the UTF-8 form; the ASCII fallback
    # keeps older clients from showing a mangled name.
    disposition = (
        f"attachment; filename=\"{bundle.filename.encode('ascii', 'replace').decode()}\"; "
        f"filename*=UTF-8''{quote(bundle.filename)}"
    )
    return Response(
        content=bundle.content,
        media_type="application/zip",
        headers={
            "Content-Disposition": disposition,
            "X-Export-Kind": bundle.kind,
        },
    )


@router.get("/api/documents/{doc_id}/resources/{resource_id}")
def api_resource_json(request: Request, doc_id: str, resource_id: str) -> dict:
    db_path = request.app.state.db_path
    row = document_resource(db_path, doc_id, resource_id)
    if row is None:
        raise HTTPException(status_code=404, detail="resource not found")
    resource = row
    return {
        "resource": {
            "id": resource["resource_id"],
            "type": resource["type"],
            "title": resource["title"],
            "page": resource["page_idx"],
            "content": resource["content"],
            "image": (
                f"/api/documents/{doc_id}/resources/{resource_id}/image"
                if resource["image_path"]
                else None
            ),
        }
    }


@router.get("/api/documents/{doc_id}/resources/{resource_id}/image")
def api_resource_image(request: Request, doc_id: str, resource_id: str) -> Response:
    db_path = request.app.state.db_path
    row = document_resource(db_path, doc_id, resource_id)
    if row is None or not row["image_path"]:
        raise HTTPException(status_code=404, detail="image not available")
    path = Path(row["image_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="image not available")
    return FileResponse(path, media_type=_MEDIA_TYPES["image"])
