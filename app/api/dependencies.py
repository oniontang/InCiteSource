"""Request-scoped access to the current library. No module-global engine."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.curation.issues import doc_row
from app.db import make_engine, session_factory


def app_engine(app: FastAPI) -> AsyncEngine:
    if app.state.search_engine is None:
        app.state.search_engine = make_engine(app.state.db_path)
    return app.state.search_engine


def app_session(request: Request) -> AsyncSession:
    return session_factory(app_engine(request.app))()


def require_document(db_path: Path, doc_id: str) -> sqlite3.Row:
    try:
        return doc_row(db_path, doc_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="document not found") from exc
