from __future__ import annotations

import shutil
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import session_factory
from app.curation import issues as issues_mod
from app.index.resources import resource_owner as _resource_owner
from app.ingest.export import ExportBundle, build_export, export_kind
from app.ingest.provenance import run_out
from app.ingest.toc import validate_toc
from app.models import Document
from app.ocr.cache import OcrCacheError, load_cached_pages
from app.ocr.parser import page_text
from app.paths import is_safe_doc_id
from app.curation.issues import (
    connect_ro as _connect,
    ext_type as _ext_type,
    file_size as _file_size,
    invalidate_stats_cache as _invalidate_cache,
)


def document_detail(db_path: Path, doc_id: str, data_dir: Path | None) -> dict | None:
    with closing(_connect(db_path)) as connection:
        doc_row = connection.execute(
            "SELECT * FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if doc_row is None:
            return None
        nodes = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM toc_nodes WHERE doc_id = ? ORDER BY id", (doc_id,)
            ).fetchall()
        ]
        chunks = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM chunks WHERE doc_id = ? ORDER BY chunk_index", (doc_id,)
            ).fetchall()
        ]
        resources = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM resources WHERE doc_id = ? ORDER BY id", (doc_id,)
            ).fetchall()
        ]
        ns_row = connection.execute(
            "SELECT id, kind FROM namespaces WHERE id = ?",
            (doc_row["namespace_id"],),
        ).fetchone()
        collection_row = connection.execute(
            "SELECT id, name FROM collections WHERE id = ?",
            (doc_row["collection_id"],),
        ).fetchone()
        note_row = connection.execute(
            "SELECT id, body, author, created_at FROM agent_notes "
            "WHERE doc_id = ? AND kind = 'ingest' ORDER BY id DESC LIMIT 1",
            (doc_id,),
        ).fetchone()

    doc = dict(doc_row)
    doc["ns"] = doc.pop("namespace_id")
    doc["nsKind"] = ns_row["kind"] if ns_row else None
    doc["type"] = doc.pop("doc_type") or _ext_type(doc["filename"])
    doc["size"] = _file_size(doc["file_path"])
    doc["collectionId"] = collection_row["id"] if collection_row else None
    doc["collectionName"] = collection_row["name"] if collection_row else None
    doc["ingestNote"] = note_row["body"] if note_row else None
    doc["ingestNoteId"] = note_row["id"] if note_row else None
    doc.pop("content_hash", None)

    children: dict[str | None, list[str]] = defaultdict(list)
    for node in nodes:
        children[node["parent_id"]].append(node["node_id"])
    direct = Counter(chunk["node_id"] for chunk in chunks if chunk["node_id"])

    subtree: dict[str, int] = {}

    def visit(node_id: str) -> int:
        if node_id in subtree:
            return subtree[node_id]
        total = direct.get(node_id, 0)
        for child in children.get(node_id, []):
            total += visit(child)
        subtree[node_id] = total
        return total

    for node in nodes:
        visit(node["node_id"])

    proxies = [SimpleNamespace(**node) for node in nodes]
    issues = validate_toc(proxies, doc.get("page_count") or 0)
    issue_by_node: dict[str, list[str]] = defaultdict(list)
    for issue in issues:
        if issue.node_id:
            issue_by_node[issue.node_id].append(issue.message)

    for node in nodes:
        node["directChunks"] = direct.get(node["node_id"], 0)
        node["subtreeChunks"] = subtree.get(node["node_id"], 0)
        node["issues"] = issue_by_node.get(node["node_id"], [])
        node["childCount"] = len(children.get(node["node_id"], []))

    # Attach each resource to exactly one chunk. Page-overlap attachment used
    # to put the same table or figure on every chunk that touched its page
    # (363 of the 672 resources in the incite corpus), so the reading stream
    # showed the same table two or three times. The owner is the most
    # specific chunk covering the page; a node-bound resource belongs to the
    # first chunk of its node.
    shaped_resources: list[tuple[dict, dict]] = []
    for resource in resources:
        shaped_resources.append(
            (
                resource,
                {
                    "id": resource["resource_id"],
                    "type": resource["type"],
                    "title": resource["title"],
                    "page": resource["page_idx"],
                    "content": resource["content"],
                    "image": f"/api/documents/{doc_id}/resources/{resource['resource_id']}/image"
                    if resource["image_path"]
                    else None,
                },
            )
        )

    def resource_owner(resource: dict) -> dict | None:
        return _resource_owner(resource, chunks)

    by_chunk: dict[int, list[dict]] = defaultdict(list)
    for resource, shaped in shaped_resources:
        owner = resource_owner(resource)
        if owner is not None:
            by_chunk[owner["chunk_index"]].append(shaped)

    for chunk in chunks:
        chunk["resources"] = by_chunk.get(chunk["chunk_index"], [])

    page_count = doc.get("page_count") or 0
    page_chunks: dict[int, list[int]] = defaultdict(list)
    for chunk in chunks:
        if chunk["page_start"] is None or chunk["page_end"] is None:
            continue
        for page in range(max(0, chunk["page_start"]), min(page_count - 1, chunk["page_end"]) + 1):
            page_chunks[page].append(chunk["chunk_index"])
    content_start = min(
        (chunk["page_start"] for chunk in chunks if chunk["page_start"] is not None),
        default=0,
    )
    content_start = max(0, min(content_start, page_count))
    non_content_pages = _non_content_pages(db_path, doc_id, data_dir, content_start)
    non_content = {
        page for page in non_content_pages if 0 <= page < page_count
    }
    coverage = [
        {
            "page": page,
            "chunks": page_chunks.get(page, []),
            "nonContent": page in non_content,
        }
        for page in range(page_count)
    ]

    stats = {
        "nodes": len(nodes),
        "chunks": len(chunks),
        "roots": sum(1 for node in nodes if node["parent_id"] is None),
        "nodesWithoutDirect": sum(
            1 for node in nodes if direct.get(node["node_id"], 0) == 0
        ),
        "leafNodesWithoutChunks": sum(
            1
            for node in nodes
            if not children.get(node["node_id"]) and direct.get(node["node_id"], 0) == 0
        ),
        "orphanChunks": sum(1 for chunk in chunks if not chunk["node_id"]),
        "shortChunks": sum(
            1 for chunk in chunks if len(chunk["content"] or "") < 50
        ),
        "unplacedNodes": sum(1 for node in nodes if node["page_start"] is None),
        "coveredPages": sum(
            1 for row in coverage if row["chunks"] and not row["nonContent"]
        ),
        "contentPages": max(0, page_count - len(non_content)),
        "nonContentPages": len(non_content),
        "missingPages": max(
            0,
            max(0, page_count - len(non_content))
            - sum(1 for row in coverage if row["chunks"] and not row["nonContent"]),
        ),
        "errors": sum(1 for issue in issues if issue.severity == "error"),
        "warnings": sum(1 for issue in issues if issue.severity == "warning"),
    }

    return {
        "document": doc,
        "nodes": nodes,
        "chunks": chunks,
        "issues": [
            {"severity": issue.severity, "message": issue.message, "nodeId": issue.node_id}
            for issue in issues
        ],
        "coverage": coverage,
        "stats": stats,
        "provenance": document_provenance(db_path, doc_id),
        "exportKind": export_kind(doc, data_dir or db_path.parent),
    }


def document_provenance(db_path: Path, doc_id: str) -> dict:
    """Current provenance + run history for one document."""
    try:
        with closing(_connect(db_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM ingest_runs WHERE doc_id = ? ORDER BY id DESC LIMIT 20",
                (doc_id,),
            ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    runs = [run_out(SimpleNamespace(**dict(row))) for row in rows]
    return {"current": runs[0] if runs else None, "history": runs}


def _non_content_pages(
    db_path: Path, doc_id: str, data_dir: Path | None, content_start: int
) -> set[int]:
    return issues_mod.non_content_pages(db_path, doc_id, data_dir, content_start)


def page_payload(
    db_path: Path, doc_id: str, page: int, data_dir: Path | None
) -> dict | None:
    if not is_safe_doc_id(doc_id):
        return None
    directory = data_dir or db_path.parent
    try:
        pages = load_cached_pages(directory / "ocr" / doc_id)
    except OcrCacheError:
        return None
    if not pages:
        return None
    target = next((item for item in pages if item.page_index == page), None)
    if target is None:
        return None
    return {
        "page": page,
        "text": page_text(target),
        "blocks": [
            {
                "label": block.label,
                "content": block.content,
                "bbox": list(block.bbox),
                "order": block.order,
            }
            for block in target.blocks
        ],
    }


def _remove_document_files(data_dir: Path, doc_id: str, file_path: str | None) -> list[str]:
    """Delete a document's files, never anything outside ``data_dir``.

    ``file_path`` is user-visible data, not a trusted path: rows written by
    tests or old imports can point at a bare filename. Anything that does
    not resolve under the data directory is left alone, so deleting a
    library row can never reach the user's Documents folder.
    """
    root = Path(data_dir).resolve()
    removed: list[str] = []

    def inside(path: Path) -> bool:
        try:
            path.resolve().relative_to(root)
        except (OSError, ValueError):
            return False
        return True

    original = Path(file_path) if file_path else None
    if original is not None and inside(original) and original.is_file():
        original.unlink(missing_ok=True)
        removed.append(str(original))
        upload_dir = original.parent
        # data/uploads/<upload_id>/<name>: the upload folder holds only this
        # file. Leave any directory not shaped exactly like that alone.
        if upload_dir.parent.name == "uploads" and inside(upload_dir):
            shutil.rmtree(upload_dir, ignore_errors=True)
            removed.append(str(upload_dir))

    for path in (
        root / "ocr" / doc_id,
        root / "resources" / doc_id,
        root / "llm" / doc_id,
        root / "converted" / f"{doc_id}.pdf",
    ):
        if not inside(path) or not path.exists():
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        removed.append(str(path))
    return removed


async def delete_document(engine: AsyncEngine, data_dir: Path, doc_id: str) -> dict:
    """Remove one document: index rows, notes, history and its files.

    Foreign-key cascades already cover the derived rows; the FTS tables
    and the two by-document history tables have no FK, so they are
    cleared here. The files are removed after the commit: a file that
    cannot be deleted must not leave the row stranded in the library.
    """
    file_path: str | None = None
    async with session_factory(engine)() as session:
        doc = await session.get(Document, doc_id)
        if doc is None:
            raise LookupError("document not found")
        file_path = doc.file_path
        for statement in (
            "DELETE FROM chunk_fts WHERE doc_id = :doc_id",
            "DELETE FROM doc_fts WHERE doc_id = :doc_id",
            "DELETE FROM usage_log WHERE doc_id = :doc_id",
            "DELETE FROM curation_outcomes WHERE doc_id = :doc_id",
        ):
            await session.execute(sqlalchemy.text(statement), {"doc_id": doc_id})
        await session.delete(doc)
        await session.commit()

    removed = _remove_document_files(data_dir, doc_id, file_path)
    # The job's doc_id is ON DELETE SET NULL, so the history row survives
    # without pointing at a document that no longer exists.
    _invalidate_cache()
    return {"deleted": doc_id, "files": removed}


def document_chunks(db_path: Path, doc_id: str) -> dict | None:
    with closing(_connect(db_path)) as connection:
        if connection.execute(
            "SELECT 1 FROM documents WHERE id = ?", (doc_id,)
        ).fetchone() is None:
            return None
        rows = connection.execute(
            """
            SELECT id, node_id, chunk_index, heading_path, page_start, page_end
            FROM chunks WHERE doc_id = ? ORDER BY chunk_index
            """,
            (doc_id,),
        ).fetchall()
    return {
        "chunks": [
            {
                "id": row["id"],
                "index": row["chunk_index"],
                "nodeId": row["node_id"],
                "path": row["heading_path"] or "",
                "page": (row["page_start"] + 1) if row["page_start"] is not None else None,
                "pageEnd": (row["page_end"] + 1) if row["page_end"] is not None else None,
            }
            for row in rows
        ]
    }


def original_file(db_path: Path, doc_id: str) -> tuple[Path, str]:
    with closing(_connect(db_path)) as connection:
        row = connection.execute(
            "SELECT file_path, filename FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
    if row is None or not row["file_path"]:
        raise LookupError("original file not recorded")
    path = Path(row["file_path"])
    if not path.is_file():
        raise LookupError("original file is missing")
    return path, row["filename"] or path.name


def export_document(db_path: Path, data_dir: Path, doc_id: str) -> ExportBundle:
    with closing(_connect(db_path)) as connection:
        row = connection.execute(
            "SELECT * FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if row is None:
            raise LookupError("document not found")
        try:
            run = connection.execute(
                "SELECT * FROM ingest_runs WHERE doc_id = ? ORDER BY id DESC LIMIT 1",
                (doc_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            run = None  # libraries created before ingest_runs
    return build_export(dict(row), data_dir, dict(run) if run else None)


def document_resource(db_path: Path, doc_id: str, resource_id: str) -> dict | None:
    with closing(_connect(db_path)) as connection:
        row = connection.execute(
            "SELECT * FROM resources WHERE doc_id = ? AND resource_id = ?",
            (doc_id, resource_id),
        ).fetchone()
    return dict(row) if row is not None else None
