from __future__ import annotations

from contextlib import closing

import sqlalchemy
from fastapi import APIRouter, HTTPException, Request

from app.models import Document
from app.api.dependencies import app_session
from app.api.schemas import CollectionIn, CollectionPatch, AssignIn
from app.curation.issues import connect_ro as _connect


router = APIRouter()


@router.get("/api/namespaces")
def api_namespaces(request: Request) -> dict:
    db_path = request.app.state.db_path
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            """
            SELECT n.id, n.kind, COUNT(d.id) AS doc_count
            FROM namespaces n
            LEFT JOIN documents d ON d.namespace_id = n.id
            GROUP BY n.id, n.kind
            ORDER BY doc_count DESC
            """
        ).fetchall()
    return {
        "namespaces": [
            {"id": row["id"], "kind": row["kind"], "count": row["doc_count"]}
            for row in rows
        ]
    }

# ── collections (topic areas) ──
def _collection_out(row, doc_count: int = 0) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description or "",
        "sortOrder": row.sort_order,
        "docCount": doc_count,
    }


@router.get("/api/collections")
def api_collections(request: Request) -> dict:
    db_path = request.app.state.db_path
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            """
            SELECT c.id, c.name, c.description, c.sort_order,
                   (SELECT COUNT(*) FROM documents d
                    WHERE d.collection_id = c.id) AS doc_count
            FROM collections c
            ORDER BY c.sort_order, c.name
            """
        ).fetchall()
        unassigned = connection.execute(
            "SELECT COUNT(*) FROM documents WHERE collection_id IS NULL"
        ).fetchone()[0]
    return {
        "collections": [
            {
                "id": row["id"],
                "name": row["name"],
                "description": row["description"] or "",
                "sortOrder": row["sort_order"],
                "docCount": row["doc_count"],
            }
            for row in rows
        ],
        "unassigned": unassigned,
    }


@router.post("/api/collections")
async def api_collection_create(request: Request, body: CollectionIn) -> dict:
    from app.index import collections as collections_mod

    async with app_session(request) as session:
        try:
            row = await collections_mod.create_collection(
                session, body.name, body.description
            )
        except ValueError as exc:
            await session.rollback()
            if "already exists" in str(exc):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        await session.commit()
        return {"collection": _collection_out(row)}


@router.patch("/api/collections/{collection_id}")
async def api_collection_update(
    request: Request,
    collection_id: str, body: CollectionPatch
) -> dict:
    from app.index import collections as collections_mod

    async with app_session(request) as session:
        try:
            row = await collections_mod.update_collection(
                session, collection_id, name=body.name, description=body.description
            )
        except ValueError as exc:
            await session.rollback()
            if "already exists" in str(exc):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await session.commit()
        count = sum(
            1
            for doc in (
                await session.execute(
                    sqlalchemy.select(Document.id).where(
                        Document.collection_id == collection_id
                    )
                )
            ).scalars()
        )
        return {"collection": _collection_out(row, count)}


@router.delete("/api/collections/{collection_id}")
async def api_collection_delete(request: Request, collection_id: str) -> dict:
    from app.index import collections as collections_mod

    async with app_session(request) as session:
        try:
            await collections_mod.delete_collection(session, collection_id)
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await session.commit()
        unassigned = (
            await session.execute(
                sqlalchemy.select(sqlalchemy.func.count())
                .select_from(Document)
                .where(Document.collection_id.is_(None))
            )
        ).scalar() or 0
    return {"deleted": collection_id, "unassigned": unassigned}


@router.put("/api/documents/collection")
async def api_documents_assign(request: Request, body: AssignIn) -> dict:
    from app.index import collections as collections_mod

    if len(body.docIds) > 500:
        raise HTTPException(
            status_code=400, detail="too many documents in one request (max 500)"
        )
    async with app_session(request) as session:
        try:
            updated, missing = await collections_mod.assign_documents(
                session, body.docIds, body.collectionId
            )
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await session.commit()
    return {"updated": updated, "missing": missing}
